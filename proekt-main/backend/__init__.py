"""
Пакет `backend` — связующее звено между фронтендом Ильи (FaceAccess HTML/JS)
и ML-модулем распознавания лиц Александра (`face_recognizer` v3.0).

Как всё устроено простыми словами:
    [Браузер / Фронтенд Ильи]  <-- HTTP / JSON -->  [backend (Flask + БД)]  <-- Python -->  [face_recognizer (OpenCV + DeepFace)]
"""

from __future__ import annotations

__version__ = "3.0.0"
