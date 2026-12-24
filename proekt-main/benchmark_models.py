#!/usr/bin/env python3
"""
Бенчмарк моделей DeepFace (Facenet512, VGG-Face, ArcFace, DeepFace).
=====================================================================

Синхронизирован с рабочим модулем `face_recognizer`:
- Использует единые пороги из `face_recognizer.config.MODEL_THRESHOLDS`.
- По умолчанию использует ту же однопроходную схему: OpenCV находит лицо и вырезает crop,
  после чего `DeepFace.represent` вызывается с `detector_backend="skip"` и `enforce_detection=False`.
- Замеряет среднее время, p95 latency, точность распознавания и пиковое потребление RAM (МБ).
- Поддерживает замер при разных разрешениях (`--resolutions 640x480 1920x1080`)
  и сравнение детекторов (`--compare-detectors opencv mtcnn retinaface`).

Запуск:
    python benchmark_models.py --dataset ./dataset --output MODEL_COMPARISON.md
    python benchmark_models.py --dataset ./dataset --resolutions 640x480 1920x1080 --compare-detectors
"""

from __future__ import annotations

import argparse
import json
import logging
import statistics
import sys
import time
import tracemalloc
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np

from face_recognizer.config import (
    BENCHMARK_DETECTORS,
    BENCHMARK_RESOLUTIONS,
    CANDIDATE_MODELS,
    COSINE_THRESHOLDS,
    DEEPFACE_CROP_BACKEND,
    DEEPFACE_ENFORCE_DETECTION,
    MVP_MAX_INFERENCE_SEC,
    MVP_MIN_SUCCESS_RATE,
)
from face_recognizer.core import (
    DeepFace,
    _cosine_distance,
    _crop_face_region,
    detect_face,
)

logger = logging.getLogger("face_recognizer.benchmark")
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


@dataclass
class ModelBenchmarkResult:
    """Сводные метрики одной модели (или пары модель × разрешение × детектор)."""

    model_name: str
    detector_backend: str
    resolution: str
    avg_inference_sec: float
    avg_inference_ms: float
    p95_inference_ms: float
    peak_ram_mb: float
    success_rate_pct: float
    matched_count: int
    total_tests: int
    failed_detections: int
    embedding_dim: int
    threshold: float
    meets_mvp: bool


def _get_process_rss_mb() -> float:
    """Возвращает текущее потребление RSS-памяти процесса в МБ (кросс-платформенно)."""
    try:
        import psutil  # type: ignore[import-untyped]

        return float(psutil.Process().memory_info().rss) / (1024 * 1024)
    except Exception:
        pass
    try:
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # На Linux ru_maxrss в КБ, на macOS — в байтах
        if sys.platform == "darwin":
            return float(usage) / (1024 * 1024)
        return float(usage) / 1024.0
    except Exception:
        _, peak = tracemalloc.get_traced_memory()
        return float(peak) / (1024 * 1024)


def collect_local_dataset(dataset_dir: Path) -> Dict[str, List[Path]]:
    """Сканирует `dataset/<person_name>/*` и возвращает словарь путей к фото."""
    if not dataset_dir.exists() or not dataset_dir.is_dir():
        raise FileNotFoundError(f"Папка с датасетом не найдена: {dataset_dir}")

    people: Dict[str, List[Path]] = {}
    for subdir in sorted(dataset_dir.iterdir()):
        if not subdir.is_dir() or subdir.name.startswith("."):
            continue
        images = [
            p
            for p in sorted(subdir.iterdir())
            if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS
        ]
        if len(images) >= 2:
            people[subdir.name] = images
        elif len(images) == 1:
            logger.warning("Пропуск '%s': требуется минимум 2 фото (эталон + тест).", subdir.name)

    if not people:
        raise RuntimeError(
            f"Не найдены подпапки с >= 2 изображениями в '{dataset_dir}'.\n"
            "Ожидается структура: dataset/<person_name>/01.jpg, 02.jpg, ..."
        )
    return people


def _load_and_resize(
    image_path: Path,
    resolution: Optional[Tuple[int, int]] = None,
) -> Optional[np.ndarray]:
    """Читает изображение с диска и опционально масштабирует к заданному разрешению."""
    bgr = cv2.imread(str(image_path))
    if bgr is None:
        return None
    if resolution is not None:
        bgr = cv2.resize(bgr, resolution, interpolation=cv2.INTER_AREA)
    return bgr


def extract_embedding(
    image_path: Path,
    model_name: str,
    detector_backend: str = "opencv",
    resolution: Optional[Tuple[int, int]] = None,
) -> Optional[np.ndarray]:
    """
    Извлекает L2-нормализованный эмбеддинг с конфигурацией, полностью синхронизированной
    с рабочим модулем `face_recognizer.core.encode_face`:
    - для `opencv`: однопроходная детекция OpenCV + crop + `detector_backend="skip"`, `enforce_detection=False`;
    - для сторонних детекторов (`mtcnn`, `retinaface`): прямой проход с `enforce_detection=False`.
    """
    bgr = _load_and_resize(image_path, resolution=resolution)
    if bgr is None or DeepFace is None:
        return None

    try:
        if detector_backend == "opencv":
            det = detect_face(bgr)
            if not det.found:
                return None
            crop = _crop_face_region(bgr, det.faces[0])
            reps = DeepFace.represent(
                img_path=crop,
                model_name=model_name,
                detector_backend=DEEPFACE_CROP_BACKEND,
                enforce_detection=DEEPFACE_ENFORCE_DETECTION,
            )
        else:
            reps = DeepFace.represent(
                img_path=bgr,
                model_name=model_name,
                detector_backend=detector_backend,
                enforce_detection=DEEPFACE_ENFORCE_DETECTION,
            )
    except Exception as exc:
        logger.warning("Ошибка извлечения эмбеддинга (%s/%s): %s", model_name, detector_backend, exc)
        return None

    if not reps:
        return None

    vec = np.asarray(reps[0]["embedding"], dtype=np.float32)
    norm = float(np.linalg.norm(vec))
    return (vec / norm) if norm > 0 else vec


def benchmark_single_model(
    model_name: str,
    people_images: Dict[str, List[Path]],
    detector_backend: str = "opencv",
    refs_per_person: int = 1,
    resolution: Optional[Tuple[int, int]] = None,
) -> ModelBenchmarkResult:
    """Прогоняет одну конфигурацию (модель × детектор × разрешение) и собирает метрики."""
    threshold = COSINE_THRESHOLDS.get(model_name, 0.68)
    res_label = f"{resolution[0]}x{resolution[1]}" if resolution else "native"
    print(
        f"\n>>> Бенчмарк: model={model_name}, detector={detector_backend}, "
        f"resolution={res_label}, threshold={threshold}"
    )

    tracemalloc.start()
    ram_before = _get_process_rss_mb()

    # Прогрев модели, чтобы первичная загрузка весов не искажала время инференса
    first_person = next(iter(people_images))
    _ = extract_embedding(
        people_images[first_person][0],
        model_name=model_name,
        detector_backend=detector_backend,
        resolution=resolution,
    )

    database: Dict[str, List[np.ndarray]] = {}
    test_pairs: List[Tuple[str, Path]] = []
    embedding_dim = 0

    for person_name, paths in people_images.items():
        for ref in paths[:refs_per_person]:
            vec = extract_embedding(
                ref,
                model_name=model_name,
                detector_backend=detector_backend,
                resolution=resolution,
            )
            if vec is not None:
                embedding_dim = int(vec.shape[0])
                database.setdefault(person_name, []).append(vec)
        for test_img in paths[refs_per_person:]:
            test_pairs.append((person_name, test_img))

    latencies_ms: List[float] = []
    matched_count = 0
    failed_detections = 0
    peak_ram = ram_before

    for expected_person, img_path in test_pairs:
        t0 = time.perf_counter()
        query_vec = extract_embedding(
            img_path,
            model_name=model_name,
            detector_backend=detector_backend,
            resolution=resolution,
        )
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        peak_ram = max(peak_ram, _get_process_rss_mb())

        if query_vec is None:
            failed_detections += 1
            continue

        best_person: Optional[str] = None
        best_dist = float("inf")
        for candidate_name, ref_vecs in database.items():
            for ref_vec in ref_vecs:
                dist = _cosine_distance(query_vec, ref_vec)
                if dist < best_dist:
                    best_dist = dist
                    best_person = candidate_name

        if best_person == expected_person and best_dist <= threshold:
            matched_count += 1

    _, traced_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    peak_ram_mb = round(max(peak_ram, traced_peak / (1024 * 1024)), 1)

    total_tests = len(test_pairs)
    avg_ms = statistics.mean(latencies_ms) if latencies_ms else 0.0
    sorted_lat = sorted(latencies_ms)
    p95_idx = min(len(sorted_lat) - 1, int(len(sorted_lat) * 0.95)) if sorted_lat else 0
    p95_ms = sorted_lat[p95_idx] if sorted_lat else 0.0
    avg_sec = avg_ms / 1000.0
    success_rate = (matched_count / total_tests * 100.0) if total_tests > 0 else 0.0
    meets_mvp = (success_rate > MVP_MIN_SUCCESS_RATE) and (avg_sec < MVP_MAX_INFERENCE_SEC)

    return ModelBenchmarkResult(
        model_name=model_name,
        detector_backend=detector_backend,
        resolution=res_label,
        avg_inference_sec=round(avg_sec, 3),
        avg_inference_ms=round(avg_ms, 1),
        p95_inference_ms=round(p95_ms, 1),
        peak_ram_mb=peak_ram_mb,
        success_rate_pct=round(success_rate, 1),
        matched_count=matched_count,
        total_tests=total_tests,
        failed_detections=failed_detections,
        embedding_dim=embedding_dim,
        threshold=threshold,
        meets_mvp=meets_mvp,
    )


def select_optimal_model(results: Sequence[ModelBenchmarkResult]) -> Optional[ModelBenchmarkResult]:
    """Выбирает оптимальную конфигурацию MVP по критериям (>90% точность, <2.0 с)."""
    passing = [r for r in results if r.meets_mvp]
    pool = passing if passing else list(results)
    if not pool:
        return None
    return max(pool, key=lambda r: r.success_rate_pct - (r.avg_inference_sec * 3.0))


def format_console_table(
    results: Sequence[ModelBenchmarkResult],
    winner: Optional[ModelBenchmarkResult],
) -> str:
    """Форматирует ASCII-таблицу для терминала."""
    headers = [
        "Model",
        "Detector",
        "Res",
        "Avg (s)",
        "p95 (ms)",
        "RAM (MB)",
        "Accuracy",
        "Matched",
        "MVP Ready",
    ]
    rows: List[List[str]] = []
    for r in results:
        is_winner = (
            winner is not None
            and r.model_name == winner.model_name
            and r.detector_backend == winner.detector_backend
            and r.resolution == winner.resolution
        )
        tag = "YES (Optimal)" if is_winner else ("YES" if r.meets_mvp else "NO")
        rows.append(
            [
                r.model_name,
                r.detector_backend,
                r.resolution,
                f"{r.avg_inference_sec:.3f}",
                f"{r.p95_inference_ms:.1f}",
                f"{r.peak_ram_mb:.1f}",
                f"{r.success_rate_pct:.1f}%",
                f"{r.matched_count}/{r.total_tests}",
                tag,
            ]
        )

    widths = [max(len(headers[i]), *(len(row[i]) for row in rows)) for i in range(len(headers))]

    def fmt(cols: Sequence[str]) -> str:
        return "| " + " | ".join(cols[i].ljust(widths[i]) for i in range(len(cols))) + " |"

    sep = "+-" + "-+-".join("-" * w for w in widths) + "-+"
    lines = ["", sep, fmt(headers), sep, *(fmt(row) for row in rows), sep]
    if winner:
        lines.append(
            f"Optimal MVP: {winner.model_name} [{winner.detector_backend}, {winner.resolution}] "
            f"({winner.success_rate_pct:.1f}%, {winner.avg_inference_sec:.3f}s, {winner.peak_ram_mb:.1f} MB RAM)"
        )
    return "\n".join(lines)


def format_markdown_report(
    results: Sequence[ModelBenchmarkResult],
    winner: Optional[ModelBenchmarkResult],
) -> str:
    """Генерирует Markdown-отчёт `MODEL_COMPARISON.md`."""
    lines = [
        "# Сравнение моделей DeepFace (синхронизированный однопроходный конвейер)",
        "",
        "| Модель | Детектор | Разрешение | Среднее время | p95 | RAM (МБ) | Точность | Успешно | Порог | Критерии MVP |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in results:
        is_winner = (
            winner is not None
            and r.model_name == winner.model_name
            and r.detector_backend == winner.detector_backend
            and r.resolution == winner.resolution
        )
        status = "Оптимальная" if is_winner else ("Да" if r.meets_mvp else "Нет")
        lines.append(
            f"| **{r.model_name}** | {r.detector_backend} | {r.resolution} "
            f"| {r.avg_inference_sec:.3f} с ({r.avg_inference_ms:.0f} мс) "
            f"| {r.p95_inference_ms:.0f} мс | {r.peak_ram_mb:.1f} "
            f"| {r.success_rate_pct:.1f}% | {r.matched_count}/{r.total_tests} "
            f"| {r.threshold:.2f} | {status} |"
        )
    return "\n".join(lines) + "\n"


def _parse_resolution(raw: str) -> Tuple[int, int]:
    parts = raw.lower().split("x")
    if len(parts) != 2:
        raise argparse.ArgumentTypeError(f"Ожидается формат WxH (например, 640x480), получено: {raw}")
    return int(parts[0]), int(parts[1])


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    parser = argparse.ArgumentParser(
        description="Бенчмарк моделей DeepFace с замером скорости, точности, RAM, разрешений и детекторов."
    )
    parser.add_argument("--dataset", type=Path, default=Path("dataset"))
    parser.add_argument("--detector", type=str, default="opencv")
    parser.add_argument(
        "--compare-detectors",
        action="store_true",
        help="Сравнить детекторы (opencv Haar vs mtcnn vs retinaface) на модели ArcFace.",
    )
    parser.add_argument(
        "--resolutions",
        nargs="*",
        type=_parse_resolution,
        default=None,
        help="Список разрешений (например: --resolutions 640x480 1920x1080).",
    )
    parser.add_argument("--refs-per-person", type=int, default=1)
    parser.add_argument("--output", type=Path, default=Path("MODEL_COMPARISON.md"))
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args()

    try:
        people_images = collect_local_dataset(args.dataset)
    except Exception as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1

    resolutions: List[Optional[Tuple[int, int]]] = (
        list(args.resolutions) if args.resolutions else [None]
    )

    results: List[ModelBenchmarkResult] = []
    for res in resolutions:
        for model_name in CANDIDATE_MODELS:
            results.append(
                benchmark_single_model(
                    model_name=model_name,
                    people_images=people_images,
                    detector_backend=args.detector,
                    refs_per_person=args.refs_per_person,
                    resolution=res,
                )
            )

    if args.compare_detectors:
        for det_name in BENCHMARK_DETECTORS:
            if det_name == args.detector:
                continue
            results.append(
                benchmark_single_model(
                    model_name="ArcFace",
                    people_images=people_images,
                    detector_backend=det_name,
                    refs_per_person=args.refs_per_person,
                    resolution=BENCHMARK_RESOLUTIONS[0],
                )
            )

    winner = select_optimal_model(results)
    print(format_console_table(results, winner))
    args.output.write_text(format_markdown_report(results, winner), encoding="utf-8")
    if args.json_out:
        args.json_out.write_text(
            json.dumps([asdict(r) for r in results], indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
