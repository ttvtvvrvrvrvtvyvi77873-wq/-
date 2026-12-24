"""Модуль распознавания лиц (`modules/recognition/`): детектор, 200d-дескрипторы, учёт входа/выхода."""

from .detector import (
    CV2_OK,
    MEDIAPIPE_OK,
    NP_OK,
    FaceDetectorHelper,
    blink_detected,
    check_face_size_liveness,
    face_size_spoof_ratio,
    liveness_check,
    make_portrait_crop,
    read_bgr_unicode,
    save_bgr_unicode,
    write_bgr_to_bmp,
)
from .matcher import (
    DESCRIPTOR_VERSION,
    onnx_engine_status,
    refresh_descriptor_version,
    compute_enrollment_descriptors,
    compute_face_descriptor,
    cosine_sim,
    match_against_people,
)
from .presence import PresenceTracker

__all__ = [
    "CV2_OK",
    "NP_OK",
    "DESCRIPTOR_VERSION",
    "FaceDetectorHelper",
    "PresenceTracker",
    "make_portrait_crop",
    "read_bgr_unicode",
    "save_bgr_unicode",
    "write_bgr_to_bmp",
    "liveness_check",
    "blink_detected",
    "check_face_size_liveness",
    "face_size_spoof_ratio",
    "MEDIAPIPE_OK",
    "compute_face_descriptor",
    "compute_enrollment_descriptors",
    "cosine_sim",
    "onnx_engine_status",
    "refresh_descriptor_version",
    "match_against_people",
]
