"""
Подсистема безопасности и соответствия 152-ФЗ (Вектор 1).
=========================================================

Реализует 6 защитных механизмов:
- 1.1 AES-256-GCM шифрование `faces_db.json` (ключ строго из `.env`, никогда не логируется)
- 1.2 Хэш-цепочка SHA-256 в аудит-логе (невозможно подделать историю без разрыва цепи)
- 1.3 Пиннинг весов модели по SHA-256 (защита от подмены файлов весов)
- 1.4 Kill switch `emergency_purge()` (безопасное многопроходное затирание + удаление)
- 1.5 Rate limiting per camera (защита от DoS-флуда с конкретной камеры)
- 1.6 HMAC-SHA256 подпись каждой записи аудит-лога с проверкой `hmac.compare_digest`
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import tempfile
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple, Union

from .core import FaceDatabase, _MODULE_LOCK, clear_database, clear_embedding_cache, load_database, save_database

logger = logging.getLogger("face_recognizer.security")

AES_KEY_ENV_VAR = "FACECORE_AES_KEY"
HMAC_KEY_ENV_VAR = "FACECORE_HMAC_KEY"


class SecurityIntegrityError(RuntimeError):
    """Исключение при нарушении целостности весов модели, шифротекста или аудит-цепочки."""


def generate_aes256_key_b64() -> str:
    """Генерирует криптостойкий 256-битный ключ (32 байта) в кодировке base64."""
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")


def _decode_aes_key(key_b64: Optional[str] = None) -> bytes:
    """Читает 32-байтный AES-ключ из аргумента или переменной окружения (без логирования)."""
    raw_b64 = key_b64 or os.environ.get(AES_KEY_ENV_VAR, "").strip()
    if not raw_b64:
        raise SecurityIntegrityError(
            f"Не задан ключ шифрования: установите переменную окружения {AES_KEY_ENV_VAR}"
        )
    try:
        key = base64.urlsafe_b64decode(raw_b64.encode("ascii"))
    except Exception as exc:
        raise SecurityIntegrityError("Некорректный формат base64 для AES-256 ключа") from exc
    if len(key) != 32:
        raise SecurityIntegrityError(f"Ожидался ключ 32 байта (AES-256), получено {len(key)}")
    return key


def ensure_env_encryption_key(env_path: Union[str, Path] = ".env") -> bool:
    """
    При первом локальном запуске проверяет наличие `FACECORE_AES_KEY` в окружении/.env.
    Если ключа нет — генерирует новый AES-256 ключ и дописывает его в `.env` (права 0600).
    Ключ НИКОГДА не выводится в логи и не возвращается в открытом виде.

    Возвращает True, если был создан новый ключ, False — если ключ уже существовал.
    """
    if os.environ.get(AES_KEY_ENV_VAR, "").strip():
        return False

    path = Path(env_path)
    existing_lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    for line in existing_lines:
        stripped = line.strip()
        if stripped.startswith(f"{AES_KEY_ENV_VAR}=") and len(stripped.split("=", 1)[1].strip()) > 0:
            os.environ[AES_KEY_ENV_VAR] = stripped.split("=", 1)[1].strip().strip('"').strip("'")
            return False

    new_key = generate_aes256_key_b64()
    os.environ[AES_KEY_ENV_VAR] = new_key
    new_hmac = generate_aes256_key_b64()
    if not os.environ.get(HMAC_KEY_ENV_VAR, "").strip():
        os.environ[HMAC_KEY_ENV_VAR] = new_hmac

    additions = [f"{AES_KEY_ENV_VAR}={new_key}"]
    if not any(l.strip().startswith(f"{HMAC_KEY_ENV_VAR}=") for l in existing_lines):
        additions.append(f"{HMAC_KEY_ENV_VAR}={new_hmac}")

    updated = "\n".join(existing_lines + additions) + "\n"
    path.write_text(updated, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    logger.info("Сгенерированы и сохранены ключи шифрования в %s (значения скрыты)", path)
    return True


def encrypt_database_bytes(plaintext: bytes, key_b64: Optional[str] = None) -> bytes:
    """Шифрует байты JSON-базы алгоритмом AES-256-GCM с уникальным 96-битным nonce."""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # type: ignore[import-untyped]
    except ImportError as exc:
        raise RuntimeError(
            "Для AES-256-GCM шифрования установите пакет: pip install cryptography==43.0.1"
        ) from exc

    key = _decode_aes_key(key_b64)
    nonce = os.urandom(12)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, associated_data=b"face_recognizer:v3")
    envelope = {
        "alg": "AES-256-GCM",
        "v": 1,
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
    }
    return json.dumps(envelope, separators=(",", ":")).encode("utf-8")


def decrypt_database_bytes(encrypted_payload: bytes, key_b64: Optional[str] = None) -> bytes:
    """Расшифровывает и проверяет тег аутентичности AES-256-GCM."""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # type: ignore[import-untyped]
    except ImportError as exc:
        raise RuntimeError(
            "Для AES-256-GCM расшифровки установите пакет: pip install cryptography==43.0.1"
        ) from exc

    key = _decode_aes_key(key_b64)
    try:
        envelope = json.loads(encrypted_payload.decode("utf-8"))
        if envelope.get("alg") != "AES-256-GCM":
            raise SecurityIntegrityError("Неподдерживаемый алгоритм шифрования базы")
        nonce = base64.b64decode(envelope["nonce"])
        ciphertext = base64.b64decode(envelope["ciphertext"])
        return AESGCM(key).decrypt(nonce, ciphertext, associated_data=b"face_recognizer:v3")
    except SecurityIntegrityError:
        raise
    except Exception as exc:
        raise SecurityIntegrityError("Ошибка расшифровки или подмены базы (AES-256-GCM)") from exc


def save_encrypted_database(
    database: FaceDatabase,
    path: Union[str, Path] = "faces_db.json.enc",
    key_b64: Optional[str] = None,
) -> Path:
    """
    Атомарно сохраняет базу в зашифрованный AES-256-GCM файл (`mkstemp` + `fsync` + `os.replace`).
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=str(target.parent)) as tmp_dir:
        plain_tmp = Path(tmp_dir) / "plain.json"
        save_database(database, plain_tmp)
        plaintext = plain_tmp.read_bytes()
        # Немедленно затираем временный открытый JSON в операционной папке
        plain_tmp.write_bytes(os.urandom(len(plaintext)))
        plain_tmp.unlink()

    encrypted = encrypt_database_bytes(plaintext, key_b64=key_b64)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".enc_db_", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(encrypted)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise

    logger.info("save_encrypted_database: зашифрованная база сохранена в %s", target)
    return target


def load_encrypted_database(
    path: Union[str, Path] = "faces_db.json.enc",
    key_b64: Optional[str] = None,
) -> FaceDatabase:
    """Загружает и расшифровывает базу AES-256-GCM; при отсутствии файла возвращает `{}`."""
    target = Path(path)
    if not target.exists():
        return {}

    plaintext = decrypt_database_bytes(target.read_bytes(), key_b64=key_b64)
    with tempfile.TemporaryDirectory(dir=str(target.parent)) as tmp_dir:
        plain_tmp = Path(tmp_dir) / "plain.json"
        plain_tmp.write_bytes(plaintext)
        try:
            return load_database(plain_tmp)
        finally:
            plain_tmp.write_bytes(os.urandom(len(plaintext)))
            plain_tmp.unlink()


class TamperEvidentAuditLog:
    """
    Аудит-лог с SHA-256 хэш-цепочкой (п. 1.2) и HMAC-SHA256 подписью (п. 1.6).

    Изменение, удаление или вставка любой записи нарушает цепочку и немедленно
    обнаруживается методом `verify_integrity()`.
    """

    GENESIS_HASH = "0" * 64

    def __init__(self, hmac_secret: Optional[Union[str, bytes]] = None) -> None:
        self._lock = threading.Lock()
        self._records: List[Dict[str, Any]] = []
        raw_secret = hmac_secret or os.environ.get(HMAC_KEY_ENV_VAR)
        if raw_secret is None:
            # Безопасный in-memory ключ сессии, если переменная окружения не задана
            self._secret = secrets.token_bytes(32)
        elif isinstance(raw_secret, str):
            self._secret = raw_secret.encode("utf-8")
        else:
            self._secret = bytes(raw_secret)

    def _compute_entry_hash(self, prev_hash: str, body: Dict[str, Any]) -> str:
        canonical = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(f"{prev_hash}|{canonical}".encode("utf-8")).hexdigest()

    def _sign_hash(self, entry_hash: str) -> str:
        return hmac.new(self._secret, entry_hash.encode("ascii"), hashlib.sha256).hexdigest()

    def append(
        self,
        event_type: str,
        name: Optional[str],
        confidence: float,
        camera_id: str = "cam-0",
        metadata: Optional[Dict[str, Any]] = None,
        timestamp: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Добавляет подписанную и связанную с предыдущей запись в аудит-лог."""
        with self._lock:
            prev_hash = self._records[-1]["entry_hash"] if self._records else self.GENESIS_HASH
            body = {
                "index": len(self._records),
                "timestamp": (timestamp or datetime.now(timezone.utc)).isoformat(),
                "event_type": event_type,
                "camera_id": camera_id,
                "name": name,
                "confidence": round(float(confidence), 4),
                "metadata": metadata or {},
            }
            entry_hash = self._compute_entry_hash(prev_hash, body)
            record = {
                **body,
                "prev_hash": prev_hash,
                "entry_hash": entry_hash,
                "hmac_sha256": self._sign_hash(entry_hash),
            }
            self._records.append(record)
            return dict(record)

    def verify_integrity(self) -> Tuple[bool, Optional[str]]:
        """Проверяет целостность всей хэш-цепочки и всех HMAC-подписей."""
        with self._lock:
            expected_prev = self.GENESIS_HASH
            for idx, rec in enumerate(self._records):
                if rec.get("prev_hash") != expected_prev:
                    return False, f"Разрыв prev_hash на записи #{idx}"
                body = {
                    "index": rec["index"],
                    "timestamp": rec["timestamp"],
                    "event_type": rec["event_type"],
                    "camera_id": rec["camera_id"],
                    "name": rec["name"],
                    "confidence": rec["confidence"],
                    "metadata": rec["metadata"],
                }
                recomputed = self._compute_entry_hash(expected_prev, body)
                if not hmac.compare_digest(recomputed, str(rec.get("entry_hash", ""))):
                    return False, f"Подделка данных (entry_hash) на записи #{idx}"
                expected_sig = self._sign_hash(recomputed)
                if not hmac.compare_digest(expected_sig, str(rec.get("hmac_sha256", ""))):
                    return False, f"Недействительная HMAC-подпись на записи #{idx}"
                expected_prev = recomputed
            return True, None

    def list_records(self, limit: int = 200) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._records[-limit:]]

    def clear(self) -> None:
        with self._lock:
            self._records.clear()


def compute_file_sha256(file_path: Union[str, Path]) -> str:
    """Потоково вычисляет SHA-256 хэш файла весов модели (чанки по 64 КБ)."""
    path = Path(file_path)
    if not path.exists() or not path.is_file():
        raise FileNotFoundError(f"Файл весов модели не найден: {path}")
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def pin_model_weights(
    model_name: str,
    weights_path: Union[str, Path],
    manifest_path: Union[str, Path] = "model_weights.sha256.json",
) -> str:
    """Фиксирует эталонный SHA-256 хэш весов при первом доверенном скачивании (п. 1.3)."""
    sha = compute_file_sha256(weights_path)
    manifest = Path(manifest_path)
    data: Dict[str, str] = {}
    if manifest.exists():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            data = {}
    data[model_name] = sha
    manifest.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    logger.info("pin_model_weights: зафиксирован SHA-256 для %s", model_name)
    return sha


def verify_model_weights(
    model_name: str,
    weights_path: Union[str, Path],
    manifest_path: Union[str, Path] = "model_weights.sha256.json",
    expected_sha256: Optional[str] = None,
) -> bool:
    """
    Проверяет SHA-256 весов перед загрузкой модели.
    При несовпадении (supply-chain атака / подмена файла) выбрасывает `SecurityIntegrityError`.
    """
    expected = expected_sha256
    if expected is None:
        manifest = Path(manifest_path)
        if not manifest.exists():
            raise SecurityIntegrityError(
                f"Манифест пиннинга весов не найден ({manifest}); выполните pin_model_weights()"
            )
        data = json.loads(manifest.read_text(encoding="utf-8"))
        expected = data.get(model_name)
        if not expected:
            raise SecurityIntegrityError(f"Для модели '{model_name}' нет закреплённого SHA-256")

    actual = compute_file_sha256(weights_path)
    if not hmac.compare_digest(actual.lower(), expected.lower()):
        logger.critical("SECURITY ALERT: подмена весов модели '%s'!", model_name)
        raise SecurityIntegrityError(
            f"Несовпадение SHA-256 для весов '{model_name}': загрузка заблокирована"
        )
    return True


def emergency_purge(
    db_path: Union[str, Path],
    database: Optional[FaceDatabase] = None,
    passes: int = 3,
) -> Dict[str, Any]:
    """
    Kill switch (п. 1.4): мгновенная очистка памяти, кэша и безопасное многопроходное
    затирание файла базы случайными байтами перед удалением.
    """
    target = Path(db_path)
    cleared_memory = False
    wiped_bytes = 0

    with _MODULE_LOCK:
        if database is not None:
            clear_database(database)
            cleared_memory = True
        clear_embedding_cache()

        file_existed = target.exists() and target.is_file()
        if file_existed:
            file_size = target.stat().st_size
            wiped_bytes = file_size
            with target.open("r+b") as f:
                for _ in range(max(1, int(passes))):
                    f.seek(0)
                    f.write(os.urandom(max(file_size, 4096)))
                    f.flush()
                    os.fsync(f.fileno())
                f.truncate(0)
                f.flush()
                os.fsync(f.fileno())
            target.unlink()

    logger.critical(
        "EMERGENCY PURGE выполнен: file=%s existed=%s wiped_bytes=%d passes=%d",
        target,
        file_existed,
        wiped_bytes,
        passes,
    )
    return {
        "purged": True,
        "path": str(target),
        "file_existed": file_existed,
        "wiped_bytes": wiped_bytes,
        "passes": max(1, int(passes)),
        "cleared_memory": cleared_memory,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


class CameraRateLimiter:
    """
    Ограничитель частоты запросов на каждую камеру (sliding window, п. 1.5).

    Защищает ML-пайплайн от DoS-флуда (например, частое махание фотографией перед камерой).
    """

    def __init__(self, max_requests_per_sec: float = 5.0, window_sec: float = 1.0) -> None:
        self.max_requests = max(1, int(round(max_requests_per_sec * window_sec)))
        self.window_sec = float(window_sec)
        self._lock = threading.Lock()
        self._timestamps: Dict[str, Deque[float]] = {}

    def allow(self, camera_id: str, now_monotonic: Optional[float] = None) -> Tuple[bool, float]:
        """
        Возвращает `(allowed, retry_after_sec)`.
        Если лимит превышен, `allowed=False` и `retry_after_sec > 0`.
        """
        now = time.monotonic() if now_monotonic is None else float(now_monotonic)
        with self._lock:
            dq = self._timestamps.setdefault(camera_id, deque())
            cutoff = now - self.window_sec
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= self.max_requests:
                retry_after = max(0.0, (dq[0] + self.window_sec) - now)
                return False, round(retry_after, 3)
            dq.append(now)
            return True, 0.0

    def reset(self, camera_id: Optional[str] = None) -> None:
        with self._lock:
            if camera_id is None:
                self._timestamps.clear()
            else:
                self._timestamps.pop(camera_id, None)
