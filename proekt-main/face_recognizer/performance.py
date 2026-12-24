"""
Модуль оптимизации производительности (Вектор 2: 440 мс -> ~150 мс).
====================================================================

Реализует 6 техник ускорения и адаптивности:
- 2.1 `OnnxArcFaceEngine` — инференс через ONNX Runtime (CPU 2–3× быстрее TensorFlow)
- 2.2 `encode_faces_batch` — пакетный (batch) прогон нескольких лиц за один вызов сети
- 2.3 `quantize_onnx_model_int8` — динамическое INT8-квантование весов ONNX
- 2.4 `warmup_pipeline` — прогрев весов и графа на старте Flask (убирает лаг 1-го запроса)
- 2.5 `FramePrefetcher` — фоновая предзагрузка кадра N+1, пока обрабатывается кадр N
- 2.6 `compute_adaptive_threshold` — ужесточение порога при падении качества кадра
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple, Union

import cv2
import numpy as np

from .config import DEFAULT_MODEL, MODEL_THRESHOLDS, QUALITY_THRESHOLDS
from .core import FaceBox, QualityReport, encode_face
from .security import verify_model_weights

logger = logging.getLogger("face_recognizer.performance")


class OnnxArcFaceEngine:
    """
    Лёгкий движок инференса ArcFace на базе ONNX Runtime (~150 мс на CPU вместо ~440 мс в TF).
    Поддерживает FP32 и INT8-квантованные модели, батчинг и проверку SHA-256 весов.
    """

    def __init__(
        self,
        model_path: Union[str, Path],
        input_size: Tuple[int, int] = (112, 112),
        expected_sha256: Optional[str] = None,
        providers: Optional[Sequence[str]] = None,
    ) -> None:
        self.model_path = Path(model_path)
        self.input_size = input_size

        if expected_sha256 is not None:
            verify_model_weights(
                model_name=self.model_path.stem,
                weights_path=self.model_path,
                expected_sha256=expected_sha256,
            )

        try:
            import onnxruntime as ort  # type: ignore[import-untyped]
        except ImportError as exc:
            raise RuntimeError(
                "Для ONNX Runtime установите пакет: pip install onnxruntime==1.19.2"
            ) from exc

        session_providers = list(providers) if providers else ["CPUExecutionProvider"]
        self._session = ort.InferenceSession(str(self.model_path), providers=session_providers)
        self._input_name = self._session.get_inputs()[0].name
        self._output_name = self._session.get_outputs()[0].name
        logger.info("OnnxArcFaceEngine загружен: %s (%s)", self.model_path.name, session_providers)

    def _preprocess_crop(self, bgr_crop: np.ndarray) -> np.ndarray:
        """Приводит BGR-кроп к NCHW float32 формату ArcFace `(RGB - 127.5) / 128.0`."""
        resized = cv2.resize(bgr_crop, self.input_size, interpolation=cv2.INTER_LINEAR)
        rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB).astype(np.float32)
        normalized = (rgb - 127.5) / 128.0
        return np.transpose(normalized, (2, 0, 1))

    def encode_batch(self, face_crops: Sequence[np.ndarray]) -> List[np.ndarray]:
        """Кодирует батч из N кропов за ОДИН вызов ONNX Runtime (п. 2.2)."""
        if not face_crops:
            return []
        batch = np.stack([self._preprocess_crop(c) for c in face_crops], axis=0).astype(np.float32)
        outputs = self._session.run([self._output_name], {self._input_name: batch})[0]

        vectors: List[np.ndarray] = []
        for row in outputs:
            vec = np.asarray(row, dtype=np.float32).ravel()
            norm = float(np.linalg.norm(vec))
            vectors.append((vec / norm) if norm > 0.0 else vec)
        return vectors

    def encode_single(self, face_crop: np.ndarray) -> np.ndarray:
        return self.encode_batch([face_crop])[0]


def encode_faces_batch(
    face_crops: Sequence[np.ndarray],
    model_name: str = DEFAULT_MODEL,
    onnx_engine: Optional[OnnxArcFaceEngine] = None,
    camera_id: str = "cam-0",
) -> List[Optional[np.ndarray]]:
    """
    Пакетное кодирование нескольких лиц за один вызов (если передан `onnx_engine`)
    или последовательный fallback через `encode_face`.
    """
    if not face_crops:
        return []
    if onnx_engine is not None:
        return list(onnx_engine.encode_batch(face_crops))

    results: List[Optional[np.ndarray]] = []
    for crop in face_crops:
        h, w = crop.shape[:2]
        results.append(
            encode_face(
                crop,
                model_name=model_name,
                face_box=FaceBox(0, 0, w, h),
                camera_id=camera_id,
            )
        )
    return results


def quantize_onnx_model_int8(
    fp32_model_path: Union[str, Path],
    int8_output_path: Union[str, Path],
) -> Path:
    """
    Выполняет динамическое INT8-квантование ONNX-модели (п. 2.3): ~4× меньше размер и ~1.5× быстрее CPU.
    """
    try:
        from onnxruntime.quantization import QuantType, quantize_dynamic  # type: ignore[import-untyped]
    except ImportError as exc:
        raise RuntimeError(
            "Для INT8-квантования установите onnxruntime: pip install onnxruntime==1.19.2"
        ) from exc

    src = Path(fp32_model_path)
    dst = Path(int8_output_path)
    if not src.exists():
        raise FileNotFoundError(f"Исходная FP32 ONNX-модель не найдена: {src}")

    quantize_dynamic(
        model_input=str(src),
        model_output=str(dst),
        weight_type=QuantType.QUInt8,
    )
    logger.info("INT8-квантование завершено: %s -> %s", src.name, dst.name)
    return dst


def warmup_pipeline(
    model_name: str = DEFAULT_MODEL,
    onnx_engine: Optional[OnnxArcFaceEngine] = None,
) -> Dict[str, Any]:
    """
    Прогревает нейросеть на старте Flask-сервера синтетическим кадром 112×112 (п. 2.4).
    Убирает 3-секундную задержку первого реального запроса.
    """
    t0 = time.perf_counter()
    dummy_crop = np.full((112, 112, 3), 128, dtype=np.uint8)
    engine_label = "onnx" if onnx_engine is not None else "deepface"

    try:
        if onnx_engine is not None:
            vec = onnx_engine.encode_single(dummy_crop)
            ok = vec is not None and vec.size > 0
        else:
            vec = encode_face(
                dummy_crop,
                model_name=model_name,
                face_box=FaceBox(0, 0, 112, 112),
                use_cache=False,
                camera_id="warmup",
            )
            ok = vec is not None
    except Exception as exc:
        logger.warning("warmup_pipeline(%s) warning: %s", engine_label, exc)
        ok = False

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    logger.info("warmup_pipeline: engine=%s model=%s ok=%s (%.1f ms)", engine_label, model_name, ok, elapsed_ms)
    return {
        "warmed_up": ok,
        "engine": engine_label,
        "model_name": model_name,
        "elapsed_ms": elapsed_ms,
    }


class FramePrefetcher:
    """
    Фоновый предзагрузчик кадров (п. 2.5): пока нейросеть обрабатывает кадр N,
    отдельный поток уже читает и декодирует кадр N+1 в память.
    """

    def __init__(self, source: Iterable[Any], buffer_size: int = 2) -> None:
        self._source = source
        self._queue: "queue.Queue[Any]" = queue.Queue(maxsize=max(1, int(buffer_size)))
        self._sentinel = object()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _producer(self) -> None:
        try:
            for item in self._source:
                if self._stop_event.is_set():
                    break
                self._queue.put(item)
        finally:
            self._queue.put(self._sentinel)

    def __iter__(self) -> Iterator[Any]:
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._producer, daemon=True)
        self._thread.start()
        try:
            while True:
                item = self._queue.get()
                if item is self._sentinel:
                    break
                yield item
        finally:
            self._stop_event.set()
            if self._thread is not None:
                self._thread.join(timeout=1.0)


def compute_adaptive_threshold(
    quality: Optional[QualityReport],
    model_name: str = DEFAULT_MODEL,
    base_threshold: Optional[float] = None,
) -> float:
    """
    Адаптивный порог косинусного расстояния (п. 2.6).

    - Чёткий, хорошо освещённый кадр -> стандартный порог модели (например, 0.68 для ArcFace).
    - Размытый, тёмный или мелкий кадр -> порог автоматически ужесточается (до ~0.50 для ArcFace),
      снижая риск ложного срабатывания на плохом кадре.
    """
    base = float(base_threshold) if base_threshold is not None else MODEL_THRESHOLDS.get(model_name, 0.68)
    if quality is None:
        return round(base, 4)

    # Нормализуем показатели резкости [0..1] и размера лица [0..1]
    sharpness_ratio = min(1.0, max(0.0, quality.laplacian_variance / max(1.0, QUALITY_THRESHOLDS.min_laplacian_variance * 3.0)))
    size_ratio = min(1.0, max(0.0, min(quality.face_width, quality.face_height) / float(QUALITY_THRESHOLDS.min_face_size_px * 2)))

    # Оптимальная яркость находится около 125; сильные отклонения уменьшают фактор
    brightness_penalty = min(1.0, abs(quality.brightness - 125.0) / 125.0)
    brightness_ratio = max(0.0, 1.0 - brightness_penalty)

    quality_factor = 0.5 * sharpness_ratio + 0.3 * size_ratio + 0.2 * brightness_ratio
    # Диапазон множителя: [0.735 .. 1.0] -> для ArcFace 0.68 это [0.50 .. 0.68]
    min_scale = 0.735
    scale = min_scale + (1.0 - min_scale) * quality_factor
    return round(base * scale, 4)
