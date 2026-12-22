# -*- coding: utf-8 -*-
"""Сервер «Умной AI-Теплицы»: REST API, автоматика, канал Arduino и PWA.

Запуск:
    python backend/server.py                          # эмулятор датчиков, порт 8000
    python backend/server.py --serial COM3            # реальная Arduino
    python backend/server.py --port 8000 --db data/greenhouse.sqlite3
    python backend/server.py --dsn postgresql://greenhouse:пароль@localhost:5432/greenhouse

Бэкенд БД выбирается ключом --dsn (или переменной окружения GREENHOUSE_DSN):
с DSN данные идут в PostgreSQL, без него — в файл SQLite.

Доступ к API закрывается ключом --token (или GREENHOUSE_TOKEN): тогда все
запросы /api/* требуют заголовок X-Api-Token либо параметр ?token=...
Исключение — разделы /api/auth/*, /api/admin/* и /api/secret/*: они защищены
паролем пользователя (Bearer-токен), иначе войти было бы невозможно.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import sys
import threading
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

try:  # запуск как модуль: python -m backend.server
    from .auth import (
        SESSION_DAYS, hash_password, new_token, normalize_username, public_user,
        validate_password, validate_role, validate_username, verify_password,
    )
    from .db import (
        DEFAULT_SETTINGS, DEVICES, ZONE_COUNT, DatabaseLike, DeviceLink, open_database,
    )
    from .arduino import ArduinoLink
    from .device_link import RemoteDeviceLink
except ImportError:  # запуск как файл: python backend/server.py
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from auth import (  # type: ignore
        SESSION_DAYS, hash_password, new_token, normalize_username, public_user,
        validate_password, validate_role, validate_username, verify_password,
    )
    from db import (  # type: ignore
        DEFAULT_SETTINGS, DEVICES, ZONE_COUNT, DatabaseLike, DeviceLink, open_database,
    )
    from arduino import ArduinoLink  # type: ignore
    from device_link import RemoteDeviceLink  # type: ignore

ROOT = Path(__file__).resolve().parent.parent
FRONT = ROOT / "front"
DEFAULT_DB = ROOT / "data" / "greenhouse.sqlite3"

ADMIN_NAME = "admin"

# Ограничитель попыток входа и регистрации: не больше N за окно, в расчёте на адрес.
AUTH_ATTEMPTS = 10
AUTH_WINDOW_SECONDS = 60

MODE_PRESETS: Dict[str, Optional[Dict[str, Any]]] = {
    "auto": {"moisture_target": 55, "moisture_threshold": 35, "temperature_threshold": 30, "light_threshold": 8000},
    "eco": {"moisture_target": 45, "moisture_threshold": 28, "temperature_threshold": 32, "light_threshold": 5000},
    "boost": {"moisture_target": 65, "moisture_threshold": 45, "temperature_threshold": 27, "light_threshold": 12000},
    "manual": None,
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")



class Application:
    """Связывает БД, канал Arduino и правила автоматики."""

    def __init__(self, db: DatabaseLike, arduino: DeviceLink, token: Optional[str] = None):
        self.db = db
        self.arduino = arduino
        # В режиме агента COM-порт держит домашний ПК: раздел /api/device/* открыт
        # ему одному, поэтому ссылку на канал храним отдельно.
        self.device_link: Optional[RemoteDeviceLink] = (
            arduino if isinstance(arduino, RemoteDeviceLink) else None)
        self.token = token or None
        self._timers: Dict[Tuple[int, str], float] = {}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._zone_names = {zone["id"]: zone["name"] for zone in db.zones()}
        self._attempts: Dict[Tuple[str, str], list] = {}
        self._attempts_lock = threading.Lock()

    def authorized(self, headers: Any, query: Dict[str, str]) -> bool:
        """Проверяет API-ключ. Без заданного ключа доступ открыт (локальный режим)."""
        if not self.token:
            return True
        provided = headers.get("X-Api-Token") or query.get("token") or ""
        return hmac.compare_digest(provided, self.token)

    def ensure_admin(self, password: Optional[str] = None) -> Optional[str]:
        """Создаёт администратора, пока аккаунтов нет.

        Возвращает сгенерированный пароль (если он не задан явно) — чтобы
        сервер мог один раз показать его в консоли. Иначе возвращает None.
        """
        if self.db.user_count():
            return None
        generated: Optional[str] = None
        if not password:
            generated = secrets.token_urlsafe(9)
            password = generated
        validate_password(password)
        self.db.create_user(ADMIN_NAME, hash_password(password), "admin")
        return generated

    def user_by_token(self, token: str) -> Optional[Dict[str, Any]]:
        return self.db.session_user(token) if token else None

    def allow_attempt(self, client: str) -> bool:
        """Свободная регистрация и вход открыты всем, поэтому попытки ограничиваем.

        Скользящее окно на адрес: без него пароль можно было бы перебирать
        без ограничений. Ограничитель живёт в памяти и обнуляется при перезапуске.
        """
        return self._allow("auth", client, AUTH_ATTEMPTS, AUTH_WINDOW_SECONDS)

    def _allow(self, bucket: str, client: str, limit: int, window: float) -> bool:
        """Скользящее окно попыток для пары «раздел + адрес»."""
        now = time.time()
        key = (bucket, client)
        with self._attempts_lock:
            recent = [moment for moment in self._attempts.get(key, []) if now - moment < window]
            if len(recent) >= limit:
                self._attempts[key] = recent
                return False
            recent.append(now)
            self._attempts[key] = recent
        return True

    def login(self, username: str, password: str) -> Dict[str, Any]:
        """Проверяет логин и пароль и открывает сессию."""
        user = self.db.find_user(normalize_username(username))
        if not user or not verify_password(password, user.get("password_hash")):
            raise ValueError("Неверный логин или пароль")
        token = new_token()
        expires = datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS)
        self.db.create_session(user["id"], token, expires)
        self.db.add_log(f"Вход в панель: {user['username']}", "info")
        return {
            "token": token,
            "user": self.user_payload(user),
            "state": self.db.user_state(user["id"]),
            "expires_in_days": SESSION_DAYS,
        }

    def logout(self, token: str) -> None:
        self.db.delete_session(token)

    def register(self, username: str, password: str) -> Dict[str, Any]:
        """Свободная регистрация: роль всегда «user», сразу открываем сессию.

        Администратора самому себе выдать нельзя — роль меняет только владелец
        аккаунта admin с секретной страницы. Регистрация открыта всем, поэтому
        обработчик входа вызывается тем же путём, что и обычный вход.
        """
        user = self.create_user(username, password, "user")
        result = self.login(user["username"], password)
        result["created"] = True
        return result

    def create_user(self, username: str, password: str, role: str = "user") -> Dict[str, Any]:
        name = validate_username(username)
        validate_password(password)
        user = self.db.create_user(name, hash_password(password), validate_role(role))
        self.db.add_log(f"Создан пользователь {name} ({user['role']})", "info")
        return user

    def delete_user(self, user_id: int) -> Dict[str, Any]:
        user = self.db.get_user(user_id)
        if not user:
            raise ValueError("Пользователь не найден")
        if user["role"] == "admin" and len(self.admins()) <= 1:
            raise ValueError("Нельзя удалить последнего администратора")
        self.db.delete_user(user_id)
        self.db.add_log(f"Удалён пользователь {user['username']}", "info")
        return user

    def admins(self) -> List[Dict[str, Any]]:
        return [user for user in self.db.list_users() if user["role"] == "admin"]

    def change_password(self, user_id: int, current: str, new: str) -> None:
        """Смена пароля: свой пароль требует подтверждения текущим."""
        user = self.db.find_user_by_id(user_id)
        if not user or not verify_password(current, user.get("password_hash")):
            raise ValueError("Текущий пароль указан неверно")
        self.db.set_user_password(user_id, hash_password(validate_password(new)))
        self.db.add_log(f"Смена пароля: {user['username']}", "info")

    def reset_password(self, user_id: int, new: str) -> None:
        """Сброс пароля администратором — текущий пароль не спрашивается."""
        if not self.db.get_user(user_id):
            raise ValueError("Пользователь не найден")
        self.db.set_user_password(user_id, hash_password(validate_password(new)))

    def save_user_state(self, user_id: int, payload: Dict[str, Any]) -> None:
        self.db.save_user_state(user_id, payload)

    def user_payload(self, user: Dict[str, Any]) -> Dict[str, Any]:
        """Строка пользователя для ответов входа: панели нужен логин и роль."""
        return public_user(user)

    def start(self) -> None:
        self.arduino.start()
        self._stop.clear()
        self._thread = threading.Thread(target=self._automation_loop, name="automation", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)
        self.arduino.stop()

    def state_payload(self) -> Dict[str, Any]:
        state_row = self.db.state()
        settings = self.db.settings()
        readings = self.db.latest_readings()
        devices = self.db.devices()

        zones = []
        temps: list = []
        moistures: list = []
        lights: list = []

        for zone in self.db.zones():
            zone_id = zone["id"]
            reading = readings.get(zone_id, {})
            zone_devices = devices.get(zone_id, {d: False for d in DEVICES})

            if reading.get("temperature") is not None:
                temps.append(reading["temperature"])
            if reading.get("moisture") is not None:
                moistures.append(reading["moisture"])
            if reading.get("light") is not None:
                lights.append(reading["light"])

            zones.append({
                "id": zone_id,
                "name": zone["name"],
                "sensors": {
                    "temperature": reading.get("temperature"),
                    "moisture": reading.get("moisture"),
                    "light": reading.get("light"),
                },
                "devices": {
                    device: {"on": bool(zone_devices.get(device)), "remaining": self.remaining(zone_id, device)}
                    for device in DEVICES
                },
                "target": settings["moisture_target"],
                "status": self._zone_status(reading, settings),
                "updated_at": reading.get("recorded_at"),
            })

        def avg(values: list) -> Optional[float]:
            return round(sum(values) / len(values), 2) if values else None

        return {
            "online": True,
            "server_time": _now_iso(),
            "mode": settings["mode"],
            "tank": state_row.get("tank"),
            "window_open": state_row.get("window_open"),
            "source": state_row.get("source"),
            "arduino": self.arduino.status(),
            "settings": settings,
            "sensors": {
                "temperature": avg(temps),
                "moisture": avg(moistures),
                "light": avg(lights),
            },
            "devices": {
                device: {"on": any(devices[z].get(device) for z in range(1, ZONE_COUNT + 1))}
                for device in DEVICES
            },
            "zones": zones,
        }

    def zone_payload(self, zone_id: int) -> Optional[Dict[str, Any]]:
        payload = self.state_payload()
        for zone in payload["zones"]:
            if zone["id"] == zone_id:
                zone["history"] = self.db.history(zone_id=zone_id, limit=60)
                return zone
        return None

    def _zone_status(self, reading: Dict[str, Any], settings: Dict[str, Any]) -> str:
        moisture = reading.get("moisture")
        temperature = reading.get("temperature")
        light = reading.get("light")
        if moisture is not None and moisture < settings["moisture_threshold"]:
            return "dry"
        if temperature is not None and temperature > settings["temperature_threshold"]:
            return "hot"
        if light is not None and light < settings["light_threshold"]:
            return "dark"
        return "ok"

    def remaining(self, zone_id: int, device: str) -> float:
        end = self._timers.get((zone_id, device))
        if not end:
            return 0.0
        return max(0.0, round(end - time.time(), 1))

    def set_device(
        self,
        zone_id: int,
        device: str,
        on: bool,
        seconds: Optional[float] = None,
        reason: str = "",
        log: bool = True,
    ) -> None:
        if device not in DEVICES:
            raise ValueError(f"Неизвестный исполнитель: {device}")
        if not 1 <= zone_id <= ZONE_COUNT:
            raise ValueError(f"Неизвестный участок: {zone_id}")

        self.db.set_device(zone_id, device, on)

        if on and seconds:
            self._timers[(zone_id, device)] = time.time() + float(seconds)
        elif not on:
            self._timers.pop((zone_id, device), None)

        self.arduino.send_command(zone_id, device, on, seconds)

        if not log:
            return
        name = self._zone_names.get(zone_id, f"Участок {zone_id}")
        labels = {"watering": "Полив", "ventilation": "Проветривание", "lighting": "Досветка"}
        suffix = f" на {int(seconds)} с" if (on and seconds) else ""
        tail = f" ({reason})" if reason else ""
        self.db.add_log(f"{name}: {labels[device]} {'запущен' if on else 'остановлен'}{suffix}{tail}", "info", zone_id)

    def set_device_all(
        self,
        device: str,
        on: bool,
        seconds: Optional[float] = None,
        reason: str = "",
    ) -> None:
        """Команда сразу всем 12 участкам (zone_id = 0 в API)."""
        for zone_id in range(1, ZONE_COUNT + 1):
            self.set_device(zone_id, device, on, seconds, reason=reason, log=False)
        labels = {"watering": "Полив", "ventilation": "Проветривание", "lighting": "Досветка"}
        scope = "включён" if on else "выключен"
        suffix = f" на {int(seconds)} с" if (on and seconds) else ""
        tail = f" ({reason})" if reason else ""
        self.db.add_log(f"Все 12 участков: {labels[device]} {scope}{suffix}{tail}", "info")

    def update_settings(self, values: Dict[str, Any]) -> Dict[str, Any]:
        return self.db.update_settings(values)

    def apply_mode(self, mode: str) -> Dict[str, Any]:
        if mode not in MODE_PRESETS:
            raise ValueError(f"Неизвестный режим: {mode}")
        values: Dict[str, Any] = {"mode": mode}
        preset = MODE_PRESETS[mode]
        if preset:
            values.update(preset)
        return self.db.update_settings(values)

    def _automation_loop(self) -> None:
        while not self._stop.wait(2.0):
            try:
                self._automation_tick()
            except Exception as exc:  # noqa: BLE001
                self.db.add_log(f"Ошибка автоматики: {exc}", "err")

    def _automation_tick(self) -> None:
        self._expire_timers()

        # Через домашнего агента показания приходят снаружи: если он молчит,
        # последние данные устарели, и решения по ним были бы выдуманными.
        link = self.arduino.status()
        if link.get("mode") == "remote" and not link.get("connected"):
            # Проверка должна совпадать с текстом записи целиком: иначе журнал
            # пополняется одной и той же строкой на каждом цикле автоматики.
            message = "Автоматика ждёт связи с платой: показания устарели"
            if not self.db.has_recent_log(message, 300):
                self.db.add_log(message, "warn")
            return

        settings = self.db.settings()
        if settings["mode"] == "manual":
            return

        readings = self.db.latest_readings()
        devices = self.db.devices()
        tank = float(self.db.state().get("tank") or 0.0)

        for zone_id in range(1, ZONE_COUNT + 1):
            reading = readings.get(zone_id, {})
            device_row = devices.get(zone_id, {})
            name = self._zone_names.get(zone_id, f"Участок {zone_id}")

            moisture = reading.get("moisture")
            temperature = reading.get("temperature")
            light = reading.get("light")

            if (settings["auto_watering"] and moisture is not None
                    and moisture < settings["moisture_threshold"] and not device_row.get("watering")):
                if tank > 5:
                    if not self.db.has_recent_log(f"{name}: автополив", 120):
                        self.db.add_log(f"{name}: автополив", "warn", zone_id)
                        self.set_device(zone_id, "watering", True, settings["watering_duration"],
                                        reason="низкая влажность")
                elif not self.db.has_recent_log("Бак пуст — полив остановлен", 300):
                    self.db.add_log("Бак пуст — полив остановлен", "warn")

            if (settings["auto_ventilation"] and temperature is not None
                    and temperature > settings["temperature_threshold"] and not device_row.get("ventilation")):
                if not self.db.has_recent_log(f"{name}: автопроветривание", 120):
                    self.db.add_log(f"{name}: автопроветривание", "warn", zone_id)
                    self.set_device(zone_id, "ventilation", True, settings["ventilation_duration"],
                                    reason="перегрев")

            if settings["auto_lighting"] and light is not None:
                should_glow = light < settings["light_threshold"]
                if should_glow != bool(device_row.get("lighting")):
                    self.set_device(zone_id, "lighting", should_glow, reason="фотопериод")

    def _expire_timers(self) -> None:
        now = time.time()
        for (zone_id, device), end in list(self._timers.items()):
            if end and now >= end:
                self._timers.pop((zone_id, device), None)
                self.set_device(zone_id, device, False, reason="таймер завершён")



# ============================================================================
# HTTP-слой
# ============================================================================
class Handler(BaseHTTPRequestHandler):
    server_version = "GreenhouseServer/2.0"
    protocol_version = "HTTP/1.1"

    def handle_one_request(self) -> None:
        self._raw_body = None
        super().handle_one_request()

    @property
    def app(self) -> Application:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        if self.path.startswith("/api/"):
            sys.stderr.write("  %s\n" % (fmt % args))

    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Api-Token, Authorization")

    def _json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _error(self, message: str, status: int = 400) -> None:
        self._json({"error": message, "status": status}, status)

    def _read_body(self) -> bytes:
        """Читает тело запроса один раз и держит его до конца обработки.

        Тело нельзя оставлять непрочитанным: Windows при закрытии сокета с
        непрочитанными данными отвечает RST, и клиент теряет уже отправленный
        ответ — например, POST на создание комнаты приходит с телом `{}`, а этот
        обработчик тело не читает. Запрос отвечал 201, но клиент видел обрыв.
        """
        if self._raw_body is None:
            length = int(self.headers.get("Content-Length") or 0)
            self._raw_body = self.rfile.read(length) if length else b""
        return self._raw_body

    def _body(self) -> Dict[str, Any]:
        raw = self._read_body()
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _query(self) -> Dict[str, str]:
        params = parse_qs(urlparse(self.path).query)
        return {key: values[0] for key, values in params.items() if values}

    @staticmethod
    def _valid_ip(value: str) -> bool:
        try:
            ipaddress.ip_address(value)
            return True
        except ValueError:
            return False

    def client_ip(self) -> str:
        """Адрес посетителя. На VPS сервер слушает только 127.0.0.1, и все
        запросы приходят от nginx, поэтому настоящий адрес берём из заголовка:
        nginx подставляет его из $remote_addr и подделать его нельзя."""
        for header in ("X-Real-IP", "X-Forwarded-For"):
            value = (self.headers.get(header) or "").split(",")[0].strip()
            if value and self._valid_ip(value):
                return value
        return self.client_address[0] if self.client_address else "?"

    def rate_client(self) -> str:
        """Ключ ограничителя для игровых действий.

        За одним адресом может сидеть несколько человек (NAT, общий выход VPN),
        поэтому при входе считаем попытки по аккаунту, а адрес оставляем только
        гостям — иначе общий счётчик упирался бы в лимит на первой же комнате.
        """
        token = self._bearer_token()
        if token:
            return "u:" + hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
        return "ip:" + self.client_ip()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path.startswith("/api/"):
            self._handle_api("GET", path)
        else:
            self._serve_static(path)

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_POST(self) -> None:  # noqa: N802
        self._read_body()
        path = urlparse(self.path).path
        if path.startswith("/api/"):
            self._handle_api("POST", path)
        else:
            self._error("Только API принимает POST", 405)

    def do_DELETE(self) -> None:  # noqa: N802
        self._read_body()
        path = urlparse(self.path).path
        if path.startswith("/api/"):
            self._handle_api("DELETE", path)
        else:
            self._error("Только API принимает DELETE", 405)

    def _bearer_token(self) -> str:
        """Токен входа из заголовка Authorization: Bearer <token>."""
        header = self.headers.get("Authorization") or ""
        if header.lower().startswith("bearer "):
            return header[7:].strip()
        return ""

    def _handle_api(self, method: str, path: str) -> None:
        app = self.app
        query = self._query()

        # Вход, профили и секретная страница защищены паролем пользователя, а не
        # общим ключом, иначе войти было бы невозможно. Общий ключ их не закрывает.
        if path.startswith(("/api/auth/", "/api/admin/", "/api/secret/",
                            "/api/profile/", "/api/profiles/")) \
                or path in ("/api/profile", "/api/profiles", "/api/achievements"):
            return self._handle_accounts_api(method, path)

        # Домашний агент приходит со своих устройств и своего токена: общий ключ
        # панели лежит в браузере, поэтому ему он не подходит.
        if path.startswith("/api/device/"):
            return self._handle_device_api(method, path)

        if not app.authorized(self.headers, query):
            return self._error("Неверный или отсутствующий API-ключ", 401)

        try:
            if method == "GET" and path == "/api/health":
                return self._json({"status": "ok", "time": _now_iso(), "zones": ZONE_COUNT,
                                   "arduino": app.arduino.status()})

            if method == "GET" and path == "/api/state":
                return self._json(app.state_payload())

            if method == "GET" and path == "/api/zones":
                return self._json({"zones": app.state_payload()["zones"]})

            match = re.fullmatch(r"/api/zones/(\d+)/history", path)
            if method == "GET" and match:
                zone_id = int(match.group(1))
                return self._json({"zone_id": zone_id, "history": app.db.history(zone_id, int(query.get("limit", 60)))})

            match = re.fullmatch(r"/api/zones/(\d+)", path)
            if method == "GET" and match:
                zone = app.zone_payload(int(match.group(1)))
                return self._json(zone) if zone else self._error("Участок не найден", 404)

            if method == "GET" and path == "/api/history":
                zone_id = int(query["zone_id"]) if query.get("zone_id") else None
                return self._json({"history": app.db.history(zone_id, int(query.get("limit", 60)))})

            if method == "GET" and path == "/api/logs":
                return self._json({"logs": app.db.logs(int(query.get("limit", 100)), query.get("level"))})

            if method == "GET" and path == "/api/settings":
                return self._json(app.db.settings())

            if method == "GET" and path == "/api/arduino":
                return self._json(app.arduino.status())

            if method == "POST" and path == "/api/devices":
                data = self._body()
                zone_id = int(data.get("zone_id") or 0)
                device = str(data.get("device") or "")
                on = bool(data.get("on"))
                seconds = float(data["seconds"]) if data.get("seconds") else None
                if not device:
                    return self._error("Не указан исполнитель (device)")
                if zone_id == 0:
                    app.set_device_all(device, on, seconds, reason="команда оператора")
                    return self._json({"ok": True, "scope": "all"})
                app.set_device(zone_id, device, on, seconds, reason="команда оператора")
                return self._json({"ok": True, "zone": app.zone_payload(zone_id)})

            if method == "POST" and path == "/api/settings":
                return self._json({"settings": app.update_settings(self._body())})

            if method == "POST" and path == "/api/mode":
                mode = str(self._body().get("mode") or "")
                app.apply_mode(mode)
                app.db.add_log(f"Режим переключён: {mode}", "info")
                return self._json({"ok": True, "settings": app.db.settings()})

            if method == "POST" and path == "/api/logs/clear":
                app.db.clear_logs()
                return self._json({"ok": True})

            return self._error(f"Не найдено: {method} {path}", 404)
        except ValueError as exc:
            return self._error(str(exc), 400)
        except Exception as exc:  # noqa: BLE001
            return self._error(f"Внутренняя ошибка: {exc}", 500)

    def _handle_accounts_api(self, method: str, path: str) -> None:
        """Вход, состояние пользователя, управление аккаунтами и данные страницы."""
        app = self.app
        try:
            token = self._bearer_token()
            user = app.user_by_token(token)
            client = self.client_ip()

            if method == "POST" and path == "/api/auth/login":
                if not app.allow_attempt(client):
                    return self._error("Слишком много попыток входа. Подождите минуту и повторите", 429)
                data = self._body()
                try:
                    result = app.login(str(data.get("username") or ""), str(data.get("password") or ""))
                except ValueError as exc:
                    return self._error(str(exc), 401)
                return self._json(result)

            if method == "POST" and path == "/api/auth/register":
                if not app.allow_attempt(client):
                    return self._error("Слишком много попыток регистрации. Подождите минуту и повторите", 429)
                data = self._body()
                try:
                    result = app.register(str(data.get("username") or ""), str(data.get("password") or ""))
                except ValueError as exc:
                    return self._error(str(exc), 400)
                return self._json(result, 201)

            if method == "POST" and path == "/api/auth/logout":
                app.logout(token)
                return self._json({"ok": True})

            if method == "GET" and path == "/api/auth/me":
                if not user:
                    return self._error("Требуется вход", 401)
                return self._json({"user": app.user_payload(user)})

            if path == "/api/auth/state":
                if not user:
                    return self._error("Требуется вход", 401)
                if method == "GET":
                    return self._json({"state": app.db.user_state(user["id"])})
                if method == "POST":
                    app.save_user_state(user["id"], self._body())
                    return self._json({"ok": True, "saved_at": _now_iso()})

            if method == "POST" and path == "/api/auth/password":
                if not user:
                    return self._error("Требуется вход", 401)
                data = self._body()
                app.change_password(user["id"], str(data.get("current") or ""), str(data.get("new") or ""))
                app.logout(token)  # после смены пароля токен закрываем: нужен новый вход
                return self._json({"ok": True, "relogin": True})

            if path == "/api/admin/users":
                if not self._require_admin(user):
                    return self._error("Нужны права администратора", 403)
                if method == "GET":
                    return self._json({"users": app.db.list_users()})
                if method == "POST":
                    data = self._body()
                    created = app.create_user(str(data.get("username") or ""),
                                              str(data.get("password") or ""),
                                              str(data.get("role") or "user"))
                    return self._json({"user": created}, 201)

            match = re.fullmatch(r"/api/admin/users/(\d+)/password", path)
            if method == "POST" and match:
                if not self._require_admin(user):
                    return self._error("Нужны права администратора", 403)
                app.reset_password(int(match.group(1)), str(self._body().get("new") or ""))
                return self._json({"ok": True})

            match = re.fullmatch(r"/api/admin/users/(\d+)", path)
            if method == "DELETE" and match:
                if not self._require_admin(user):
                    return self._error("Нужны права администратора", 403)
                return self._json({"ok": True, "user": app.delete_user(int(match.group(1)))})

            if path == "/api/secret/data":
                if not user:
                    return self._error("Требуется вход", 401)
                if method == "GET":
                    return self._json({"data": app.db.secret_data()})
                if not self._require_admin(user):
                    return self._error("Нужны права администратора", 403)
                if method == "POST":
                    data = self._body()
                    name = str(data.get("name") or "").strip()
                    if not name:
                        return self._error("Не указано имя записи (name)")
                    entry = app.db.set_secret_data(name, str(data.get("value") or ""))
                    return self._json({"entry": entry})

            match = re.fullmatch(r"/api/secret/data/(\d+)", path)
            if method == "DELETE" and match:
                if not self._require_admin(user):
                    return self._error("Нужны права администратора", 403)
                if not app.db.delete_secret_data(int(match.group(1))):
                    return self._error("Запись не найдена", 404)
                return self._json({"ok": True})

            return self._error(f"Не найдено: {method} {path}", 404)
        except ValueError as exc:
            return self._error(str(exc), 400)
        except Exception as exc:  # noqa: BLE001
            return self._error(f"Внутренняя ошибка: {exc}", 500)

    def _handle_device_api(self, method: str, path: str) -> None:
        """Приём показаний от домашнего агента и выдача ему команд к плате.

        Раздел отделён от /api/* намеренно: общий ключ панели лежит в браузере,
        а агенту нужен свой секрет, который известен только домашнему ПК.
        """
        app = self.app
        link = app.device_link
        if link is None:
            return self._error("Сервер работает с платой напрямую: раздел агента выключен", 404)
        provided = self._device_token()
        if not provided or not hmac.compare_digest(provided, link.token):
            return self._error("Неверный или отсутствующий токен устройства", 401)

        try:
            if method == "GET" and path == "/api/device/status":
                return self._json(link.status())

            if method == "POST" and path == "/api/device/sync":
                result = link.ingest(self._body())
                link.prune()
                result["server_time"] = _now_iso()
                # Агенту нужны включённые исполнители: дома он эмулирует датчики,
                # а полив и досветка меняют их показания.
                result["devices"] = link.devices_payload()
                return self._json(result)

            if method == "POST" and path == "/api/device/ack":
                data = self._body()
                done = link.acknowledge(data.get("applied") or [], data.get("errors") or {})
                return self._json({"ok": True, "applied": done})

            return self._error(f"Не найдено: {method} {path}", 404)
        except ValueError as exc:
            return self._error(str(exc), 400)
        except Exception as exc:  # noqa: BLE001
            return self._error(f"Внутренняя ошибка: {exc}", 500)

    @staticmethod
    def _require_admin(user: Optional[Dict[str, Any]]) -> bool:
        return bool(user and user.get("role") == "admin")

    def _serve_static(self, path: str) -> None:
        if path in ("", "/"):
            path = "/index.html"
        target = (FRONT / path.lstrip("/")).resolve()

        try:
            target.relative_to(FRONT.resolve())
        except ValueError:
            return self._error("Недопустимый путь", 403)

        if target.is_dir():
            target = target / "index.html"
        if not target.exists() or not target.is_file():
            return self._error("Файл не найден", 404)

        mime, _ = mimetypes.guess_type(str(target))
        if target.name.endswith(".webmanifest"):
            mime = "application/manifest+json"
        mime = mime or "application/octet-stream"
        if mime.startswith(("text/", "application/javascript", "application/json")) or target.suffix in (".js", ".css"):
            mime += "; charset=utf-8"
        body = target.read_bytes()

        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self._cors()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)


def create_server(host: str, port: int, database: DatabaseLike, serial_port: Optional[str],
                  baud: int, simulator: bool, token: Optional[str] = None,
                  admin_password: Optional[str] = None, device_remote: bool = False,
                  device_token: Optional[str] = None) -> ThreadingHTTPServer:
    database.initialize()
    database.purge_sessions()
    link: DeviceLink
    if device_remote:
        # Плата осталась дома: COM-порт держит агент, а сервер только принимает
        # показания и отдаёт ему команды из очереди.
        link = RemoteDeviceLink(database, token=device_token or "")
    else:
        link = ArduinoLink(database, port=serial_port, baudrate=baud, allow_simulator=simulator)
    app = Application(database, link, token)

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    server.app = app  # type: ignore[attr-defined]
    # Пароль админа показываем один раз — при самом первом создании аккаунта.
    server.admin_password = app.ensure_admin(admin_password)  # type: ignore[attr-defined]
    app.start()
    return server

def _mask_dsn(dsn: str) -> str:
    """Скрывает пароль в строке подключения, чтобы он не попал в вывод."""
    return re.sub(r"://([^:/@]+):[^@]*@", r"://\1:***@", dsn)

def main() -> None:
    parser = argparse.ArgumentParser(description="Сервер умной теплицы (12 участков)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB,
                        help="файл SQLite (используется, если не задан --dsn)")
    parser.add_argument("--dsn", default=os.environ.get("GREENHOUSE_DSN"),
                        help="строка подключения PostgreSQL, например "
                             "postgresql://greenhouse:пароль@localhost:5432/greenhouse")
    parser.add_argument("--token", default=os.environ.get("GREENHOUSE_TOKEN"),
                        help="API-ключ: если задан, все запросы /api/* требуют заголовок "
                             "X-Api-Token или параметр ?token=...")
    parser.add_argument("--admin-password", default=os.environ.get("GREENHOUSE_ADMIN_PASSWORD"),
                        help="пароль администратора «admin» при самом первом запуске; "
                             "если не задан, сервер сгенерирует и напечатает его")
    parser.add_argument("--serial", dest="serial_port", default=None, help="COM-порт Arduino, например COM3")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--no-simulator", action="store_true", help="запретить эмулятор (нужна реальная плата)")
    parser.add_argument("--device-remote", action="store_true",
                        help="режим домашнего агента: плата не здесь, показания приносит "
                             "device_agent.py, команды уходят через очередь")
    parser.add_argument("--device-token", default=os.environ.get("GREENHOUSE_DEVICE_TOKEN"),
                        help="токен домашнего агента (обязателен вместе с --device-remote)")
    parser.add_argument("--open", action="store_true", help="открыть панель в браузере")
    args = parser.parse_args()

    if args.device_remote and not args.device_token:
        parser.error("режим --device-remote требует --device-token (или GREENHOUSE_DEVICE_TOKEN): "
                     "агент дома доказывает им, что он свой")

    database = open_database(args.db, args.dsn)
    server = create_server(args.host, args.port, database,
                           args.serial_port, args.baud, not args.no_simulator, args.token,
                           args.admin_password, args.device_remote, args.device_token)
    url = f"http://{args.host}:{server.server_port}/"
    print(f"Теплица: {url}")
    print(f"Участков: {ZONE_COUNT}, БД: {_mask_dsn(args.dsn) if args.dsn else args.db}")
    print(f"API-ключ: {'включён' if args.token else 'выключен'}")
    generated = getattr(server, "admin_password", None)
    if generated:
        print(f"Создан администратор «{ADMIN_NAME}». Пароль: {generated}")
        print("Смените пароль после входа или задайте GREENHOUSE_ADMIN_PASSWORD до первого запуска.")
    print(f"Секретная страница: {url}TriEblanaiPraktika")
    # flush: сервер часто запускают как фоновый процесс, и буферизованный вывод
    # со сгенерированным паролем администратора был бы потерян.
    sys.stdout.flush()
    if not args.token and args.host not in ("127.0.0.1", "localhost", "::1"):
        print("ВНИМАНИЕ: сервер опубликован по сети без API-ключа — команды теплице "
              "доступны любому. Задайте --token или GREENHOUSE_TOKEN.", file=sys.stderr)
    if args.device_remote:
        print("Датчики: домашний агент — плата подключена к другому компьютеру "
              "(backend/device_agent.py)")
        print("Раздел агента: POST /api/device/sync и /api/device/ack по устройство-токену")
    else:
        print("Датчики: " + (f"Arduino {args.serial_port}" if args.serial_port
                             else "эмулятор (Arduino не подключена)"))
    if args.open:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nОстановка...")
    finally:
        server.app.stop()  # type: ignore[attr-defined]
        server.server_close()


if __name__ == "__main__":
    main()
