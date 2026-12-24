"""Модуль распознавания лиц (`modules/recognition/`): детектор, 200d-дескрипторы, учёт входа/выхода."""

from .detector import (
    CV2_OK,
    NP_OK,
    FaceDetectorHelper,
    make_portrait_crop,
    read_bgr_unicode,
    save_bgr_unicode,
    write_bgr_to_bmp,
)
from .matcher import (
    DESCRIPTOR_VERSION,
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
    "compute_face_descriptor",
    "compute_enrollment_descriptors",
    "cosine_sim",
    "match_against_people",
]
