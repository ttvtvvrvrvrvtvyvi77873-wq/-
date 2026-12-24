"""
Управление жизненным циклом веб-сервера Flask (`modules/web_portal/controller.py`).
===================================================================================

Позволяет из C++ консоли администратора (Control Plane):
  1. Включать и выключать Data Plane веб-портал ОДНОЙ кнопкой.
  2. Выбирать режим доступа сайта:
     - `lan`    («Одна Wi-Fi сеть», `0.0.0.0:5000`) — сайт доступен только устройствам в вашей
       Wi-Fi / LAN сети (или на раздаваемой точке доступа). Внешний интернет отсекается бэкендом.
     - `public` («Для всех (сеть)», `0.0.0.0:5000`) — сайт открыт для всех устройств (Wi-Fi, VPN,
       внешние подключения) и работает автономно даже после закрытия `FaceAccess.exe`.
       Сотрудники всегда видят только страницу входа и свои данные по RBAC, БЕЗ доступа к админке!
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Optional


def _ip_priority(ip: str) -> int:
    """Чем меньше число, тем выше приоритет Wi-Fi / LAN адреса для устройств в той же сети."""
    if not ip or ip.startswith("127.") or ip.startswith("169.254."):
        return 99
    if ip.startswith("192.168.56.") or ip.startswith("192.168.99."):
        return 80  # VirtualBox / Docker host-only
    if ip == "192.168.137.1":
        return 5  # Windows Mobile Hotspot («раздатчик Wi-Fi»)
    if ip.startswith("192.168."):
        return 10  # Стандартный домашний / офисный Wi-Fi роутер
    if ip.startswith("10."):
        return 15  # Корпоративный Wi-Fi / LAN
    if ip.startswith("172."):
        parts = ip.split(".")
        if len(parts) == 4 and parts[1].isdigit() and 16 <= int(parts[1]) <= 31:
            return 25
    return 50


def detect_lan_ips() -> list[str]:
    """Возвращает отсортированный список локальных IPv4-адресов Wi-Fi / LAN этого ПК."""
    found: set[str] = set()
    for target in (("8.8.8.8", 80), ("1.1.1.1", 80), ("192.168.1.1", 80)):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(0.25)
            try:
                sock.connect(target)
                ip = sock.getsockname()[0]
                if ip and not ip.startswith("127."):
                    found.add(ip)
            finally:
                sock.close()
        except OSError:
            pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = str(info[4][0])
            if ip and not ip.startswith("127."):
                found.add(ip)
    except OSError:
        pass
    return sorted(found, key=lambda addr: (_ip_priority(addr), addr))


def detect_lan_ip() -> str:
    """Определяет основной локальный IPv4-адрес Wi-Fi / точки доступа компьютера."""
    ips = detect_lan_ips()
    return ips[0] if ips else "127.0.0.1"


def is_windows_firewall_open(port: int) -> bool:
    """Проверяет, есть ли на Windows разрешающее правило брандмауэра для TCP-порта Wi-Fi."""
    if os.name != "nt":
        return True
    try:
        port_i = max(1, min(65535, int(port)))
        rule_name = f"FaceAccess Web Portal TCP {port_i}"
        res = subprocess.run(
            ["netsh", "advfirewall", "firewall", "show", "rule", f"name={rule_name}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=1.5,
            check=False,
            creationflags=0x08000000,
        )
        return res.returncode == 0
    except Exception:
        return False


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == 259  # STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _terminate_pid(pid: int) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
            )
        except Exception:
            pass
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass


def normalize_web_access_mode(raw: str) -> str:
    """Нормализует режим веб-доступа в `lan` (Одна Wi-Fi сеть) или `public` (Для всех)."""
    val = str(raw or "").strip().lower()
    if val in ("public", "all", "internet", "network"):
        return "public"
    return "lan"


class WebServerController:
    """Запускает и управляет `run.py --no-warmup` в режиме «Одна Wi-Fi сеть» (`lan`) или «Для всех» (`public`)."""

    def __init__(self, repo_root: Path, on_log: Optional[Callable[[str], None]] = None) -> None:
        self.repo_root = Path(repo_root)
        self.on_log = on_log
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._pid_file = self.repo_root / "desktop_data" / "web_portal.pid"
        self.port = int(os.environ.get("FLASK_PORT", "5000"))

        env_mode = os.environ.get("WEB_ACCESS_MODE", "").strip().lower()
        self.access_mode = normalize_web_access_mode(env_mode) if env_mode else "lan"
        self.host = "0.0.0.0"

    def _log(self, msg: str) -> None:
        if self.on_log:
            self.on_log(msg)

    def _read_pid_state(self) -> Optional[Dict[str, object]]:
        if not self._pid_file.exists():
            return None
        try:
            data = json.loads(self._pid_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and int(data.get("pid", 0)) > 0:
                return data
        except Exception:
            pass
        return None

    def _write_pid_state(self, pid: int, host: str, port: int, mode: str) -> None:
        try:
            self._pid_file.parent.mkdir(parents=True, exist_ok=True)
            self._pid_file.write_text(
                json.dumps({"pid": int(pid), "host": host, "port": int(port), "mode": mode}, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception:
            pass

    def _clear_pid_state(self) -> None:
        try:
            if self._pid_file.exists():
                self._pid_file.unlink()
        except Exception:
            pass

    def _is_port_open(self, host: str, port: int) -> bool:
        check_host = "127.0.0.1" if host in ("0.0.0.0", "", "::") else host
        try:
            with socket.create_connection((check_host, port), timeout=0.35):
                return True
        except OSError:
            return False

    def is_running(self) -> bool:
        with self._lock:
            if self._proc is not None:
                if self._proc.poll() is None:
                    return True
                self._proc = None

            # Проверяем автономно работающий веб-сервер (даже если FaceAccess.exe закрывали!)
            saved = self._read_pid_state()
            if saved:
                pid = int(saved.get("pid", 0))
                port = int(saved.get("port", self.port))
                if _pid_alive(pid) and self._is_port_open("127.0.0.1", port):
                    self.host = str(saved.get("host", self.host))
                    self.port = port
                    self.access_mode = normalize_web_access_mode(str(saved.get("mode", self.access_mode)))
                    return True
                self._clear_pid_state()
            return False

    def status(self) -> Dict[str, object]:
        running = self.is_running()
        lan_ips = detect_lan_ips()
        lan_ip = lan_ips[0] if lan_ips else "127.0.0.1"
        local_url = f"http://127.0.0.1:{self.port}"
        network_url = f"http://{lan_ip}:{self.port}"
        primary_url = network_url if lan_ip != "127.0.0.1" else local_url
        saved = self._read_pid_state()
        pid = 0
        if running:
            if self._proc is not None and self._proc.poll() is None:
                pid = self._proc.pid
            elif saved:
                pid = int(saved.get("pid", 0))
        return {
            "running": running,
            "host": self.host,
            "port": self.port,
            "access_mode": self.access_mode,
            "url": primary_url,
            "local_url": local_url,
            "network_url": network_url,
            "lan_ip": lan_ip,
            "lan_urls": [f"http://{ip}:{self.port}" for ip in lan_ips[:4]],
            "firewall_open": is_windows_firewall_open(self.port),
            "pid": pid,
        }

    def set_access_mode(self, mode: str) -> Dict[str, object]:
        clean = normalize_web_access_mode(mode)
        was_running = self.is_running()
        self.access_mode = clean
        self.host = "0.0.0.0"
        os.environ["WEB_ACCESS_MODE"] = clean
        os.environ["FLASK_HOST"] = self.host

        if was_running:
            self.stop()
            return self.start(host=self.host, port=self.port)

        st = self.status()
        msg = (
            f"Режим сайта: ДЛЯ ВСЕХ ({st['network_url']} — открыт для всех устройств и внешних подключений)."
            if clean == "public"
            else f"Режим сайта: ОДНА Wi-Fi СЕТЬ ({st['network_url']} — доступ только устройствам в вашей Wi-Fi/LAN сети)."
        )
        self._log("[Web] " + msg)
        return {**st, "ok": True, "message": msg}

    def start(self, host: Optional[str] = None, port: Optional[int] = None) -> Dict[str, object]:
        if self.is_running():
            return {**self.status(), "ok": True, "message": "Веб-сервер уже запущен."}

        with self._lock:
            self.host = host.strip() if host else "0.0.0.0"
            self.port = int(port or os.environ.get("FLASK_PORT", str(self.port)))

            run_py = self.repo_root / "run.py"
            if not run_py.exists():
                return {"ok": False, "running": False, "message": f"Не найден файл {run_py}"}

            env = os.environ.copy()
            env["PYTHONUNBUFFERED"] = "1"
            env["FLASK_HOST"] = self.host
            env["FLASK_PORT"] = str(self.port)
            env["WEB_ACCESS_MODE"] = self.access_mode

            # В обоих сетевых режимах (Одна Wi-Fi сеть и Для всех) портал работает автономно
            detached = True
            popen_kwargs: Dict[str, object] = {
                "cwd": str(self.repo_root),
                "env": env,
            }
            if detached:
                # В режиме «Для всех в сети» веб-портал стартует автономно:
                # его можно не закрывать при выходе из FaceAccess.exe, и сотрудники
                # спокойно заходят на страницу входа, даже не трогая админское приложение.
                log_path = self.repo_root / "desktop_data" / "web_portal.log"
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_file = open(log_path, "a", encoding="utf-8")
                popen_kwargs["stdout"] = log_file
                popen_kwargs["stderr"] = subprocess.STDOUT
                if os.name == "nt":
                    # CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS | CREATE_NO_WINDOW
                    popen_kwargs["creationflags"] = 0x00000200 | 0x00000008 | 0x08000000
                else:
                    popen_kwargs["start_new_session"] = True
            else:
                popen_kwargs["stdout"] = subprocess.PIPE
                popen_kwargs["stderr"] = subprocess.STDOUT
                popen_kwargs["text"] = True
                popen_kwargs["encoding"] = "utf-8"
                popen_kwargs["errors"] = "replace"
                if os.name == "nt":
                    popen_kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW

            try:
                self._proc = subprocess.Popen(
                    [sys.executable, str(run_py), "--host", self.host, "--port", str(self.port), "--no-warmup"],
                    **popen_kwargs,  # type: ignore[arg-type]
                )
            except Exception as exc:
                self._proc = None
                return {"ok": False, "running": False, "message": f"Ошибка запуска веб-сервера: {exc}"}

            self._write_pid_state(self._proc.pid, self.host, self.port, self.access_mode)
            proc_ref = self._proc

            if not detached and proc_ref.stdout is not None:
                def _pump_logs() -> None:
                    if proc_ref.stdout is None:
                        return
                    for raw in proc_ref.stdout:
                        line = raw.strip()
                        if line:
                            self._log("[Web] " + line)

                threading.Thread(target=_pump_logs, daemon=True).start()

        deadline = time.time() + 3.5
        while time.time() < deadline:
            if not self.is_running():
                return {
                    "ok": False,
                    "running": False,
                    "message": "Веб-сервер остановился при старте. Убедитесь, что установлен Flask (`pip install flask`).",
                }
            if self._is_port_open(self.host, self.port):
                break
            time.sleep(0.15)

        st = self.status()
        fw_hint = "" if st.get("firewall_open") else " (если с другого устройства не открывается — нажмите «Порт Wi-Fi»)"
        if self.access_mode == "public":
            self._log(f"[Web] Сайт ОТКРЫТ ДЛЯ ВСЕХ (сеть / внешние): {st['network_url']}{fw_hint}")
            msg = f"Сайт открыт для всех: {st['network_url']}"
        else:
            self._log(f"[Web] Сайт ОТКРЫТ В ОДНОЙ Wi-Fi СЕТИ: {st['network_url']}{fw_hint}")
            msg = f"Сайт доступен в вашей Wi-Fi сети: {st['network_url']}"
        return {**st, "ok": True, "message": msg}

    def stop(self) -> Dict[str, object]:
        with self._lock:
            proc = self._proc
            self._proc = None
            saved = self._read_pid_state()

        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        elif saved:
            _terminate_pid(int(saved.get("pid", 0)))

        self._clear_pid_state()
        self._log("[Web] Веб-портал (Data Plane) остановлен администратором.")
        st = self.status()
        return {**st, "ok": True, "message": "Веб-портал остановлен."}

    def shutdown_on_app_exit(self) -> None:
        """
        Вызывается при закрытии FaceAccess.exe:
        В сетевых режимах (`lan` и `public`) веб-портал остаётся работать автономно для сотрудников!
        """
        if self.access_mode in ("lan", "public"):
            return
        self.stop()

    def toggle(self) -> Dict[str, object]:
        if self.is_running():
            return self.stop()
        return self.start()
