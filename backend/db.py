# -*- coding: utf-8 -*-
"""Слой доступа к данным (SQLite) панели «Умная AI-Теплица».

Схема: 12 участков, показания датчиков, исполнители, настройки, журнал,
аккаунты панели и очередь команд домашнему агенту.

Второй бэкенд — PostgreSQL (backend/db_postgres.py) с тем же набором методов.
Бэкенд выбирается функцией open_database().
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Set, Tuple, Union

if TYPE_CHECKING:  # psycopg нужен только при работе с PostgreSQL
    from .db_postgres import PostgresDatabase

ZONE_COUNT = 12
ZONE_NAMES = [f"Участок {i}" for i in range(1, ZONE_COUNT + 1)]

DEVICES = ("watering", "ventilation", "lighting")

DEFAULT_SETTINGS: Dict[str, Any] = {
    "mode": "auto",
    "moisture_target": 55.0,
    "moisture_threshold": 35.0,
    "temperature_threshold": 30.0,
    "light_threshold": 8000.0,
    "photoperiod": 14.0,
    "watering_duration": 10.0,
    "ventilation_duration": 30.0,
    "auto_watering": 1,
    "auto_ventilation": 1,
    "auto_lighting": 0,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS zones (
    id       INTEGER PRIMARY KEY,
    name     TEXT    NOT NULL,
    position INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS readings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    zone_id     INTEGER NOT NULL REFERENCES zones(id),
    temperature REAL,
    moisture    REAL,
    light       REAL,
    recorded_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE INDEX IF NOT EXISTS idx_readings_zone ON readings(zone_id, id DESC);

CREATE TABLE IF NOT EXISTS zone_devices (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    zone_id    INTEGER NOT NULL REFERENCES zones(id),
    name       TEXT    NOT NULL,
    enabled    INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
    updated_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE(zone_id, name)
);

CREATE TABLE IF NOT EXISTS settings (
    id                    INTEGER PRIMARY KEY CHECK(id = 1),
    mode                  TEXT    NOT NULL DEFAULT 'auto',
    moisture_target       REAL    NOT NULL DEFAULT 55,
    moisture_threshold    REAL    NOT NULL DEFAULT 35,
    temperature_threshold REAL    NOT NULL DEFAULT 30,
    light_threshold       REAL    NOT NULL DEFAULT 8000,
    photoperiod           REAL    NOT NULL DEFAULT 14,
    watering_duration     REAL    NOT NULL DEFAULT 10,
    ventilation_duration  REAL    NOT NULL DEFAULT 30,
    auto_watering         INTEGER NOT NULL DEFAULT 1,
    auto_ventilation      INTEGER NOT NULL DEFAULT 1,
    auto_lighting         INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS state (
    id          INTEGER PRIMARY KEY CHECK(id = 1),
    tank        REAL    NOT NULL DEFAULT 78,
    window_open REAL    NOT NULL DEFAULT 0,
    source      TEXT    NOT NULL DEFAULT 'simulator',
    port        TEXT,
    updated_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS logs (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    level   TEXT    NOT NULL DEFAULT 'info',
    zone_id INTEGER,
    message TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_logs_ts ON logs(id DESC);

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT    NOT NULL,
    password_hash TEXT    NOT NULL,
    role          TEXT    NOT NULL DEFAULT 'user' CHECK(role IN ('admin','user')),
    created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_users_name ON users(username);

CREATE TABLE IF NOT EXISTS auth_sessions (
    token      TEXT    PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at TEXT    NOT NULL,
    created_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE INDEX IF NOT EXISTS idx_sessions_user ON auth_sessions(user_id);

CREATE TABLE IF NOT EXISTS user_states (
    user_id    INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    payload    TEXT    NOT NULL,
    updated_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS secret_data (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT    NOT NULL,
    value      TEXT    NOT NULL DEFAULT '',
    updated_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_secret_name ON secret_data(name);

-- Очередь команд домашнему агенту: сервер на VPS не держит COM-порт, поэтому
-- записывает команду сюда, агент забирает её, применяет к плате и подтверждает.
CREATE TABLE IF NOT EXISTS device_commands (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    zone_id      INTEGER NOT NULL,
    device       TEXT    NOT NULL,
    on_state     INTEGER NOT NULL,
    seconds      REAL,
    created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    delivered_at TEXT,
    applied_at   TEXT,
    error        TEXT    NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_device_commands_open ON device_commands (applied_at, id);
"""

LATE_COLUMNS: Tuple[Tuple[str, str, str], ...] = (

)

LATE_INDEXES: Tuple[str, ...] = ()

def _iso(value: datetime) -> str:
    """Момент времени в формате, который хранит SQLite: 2026-10-12T20:23:39.739Z."""
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

def _now() -> str:
    return _iso(datetime.now(timezone.utc))

def _command(row: Dict[str, Any]) -> Dict[str, Any]:
    """Строка очереди команд в том виде, в каком её ждёт домашний агент."""
    data = dict(row)
    data["id"] = int(data["id"])
    data["zone_id"] = int(data["zone_id"])
    data["on"] = bool(data["on_state"])
    data["seconds"] = float(data["seconds"]) if data.get("seconds") is not None else None
    return data


class Database:
    """Тонкая обёртка над SQLite. Соединение открывается на каждую операцию."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(str(self.path), timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript(SCHEMA)
            self._migrate(db)
            db.executemany(
                "INSERT OR IGNORE INTO zones (id, name, position) VALUES (?, ?, ?)",
                [(i, name, i) for i, name in enumerate(ZONE_NAMES, start=1)],
            )
            cols = ", ".join(DEFAULT_SETTINGS)
            marks = ", ".join("?" for _ in DEFAULT_SETTINGS)
            db.execute(
                f"INSERT OR IGNORE INTO settings (id, {cols}) VALUES (1, {marks})",
                tuple(DEFAULT_SETTINGS.values()),
            )
            db.execute("INSERT OR IGNORE INTO state (id) VALUES (1)")
            db.executemany(
                "INSERT OR IGNORE INTO zone_devices (zone_id, name, enabled) VALUES (?, ?, 0)",
                [(z, d) for z in range(1, ZONE_COUNT + 1) for d in DEVICES],
            )

    @staticmethod
    def _migrate(db: sqlite3.Connection) -> None:
        """Догоняет схему на базах, созданных прошлыми версиями сервера."""
        for table, column, definition in LATE_COLUMNS:
            known = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
            if column not in known:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        for statement in LATE_INDEXES:
            db.execute(statement)

    def zones(self) -> List[Dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute("SELECT id, name, position FROM zones ORDER BY position").fetchall()
        return [dict(row) for row in rows]

    def state(self) -> Dict[str, Any]:
        with self.connect() as db:
            row = db.execute("SELECT tank, window_open, source, port, updated_at FROM state WHERE id = 1").fetchone()
        return dict(row) if row else {"tank": 78, "window_open": 0, "source": "simulator", "port": None, "updated_at": _now()}

    def set_state(self, **fields) -> None:
        if not fields:
            return
        fields["updated_at"] = _now()
        assignments = ", ".join(f"{key} = ?" for key in fields)
        with self.connect() as db:
            db.execute(f"UPDATE state SET {assignments} WHERE id = 1", tuple(fields.values()))

    def settings(self) -> Dict[str, Any]:
        with self.connect() as db:
            row = db.execute("SELECT * FROM settings WHERE id = 1").fetchone()
        data = dict(row) if row else dict(DEFAULT_SETTINGS)
        data.pop("id", None)
        return data

    def update_settings(self, values: Dict[str, Any]) -> Dict[str, Any]:
        allowed = set(DEFAULT_SETTINGS)
        clean = {k: v for k, v in values.items() if k in allowed}
        if clean:
            assignments = ", ".join(f"{key} = ?" for key in clean)
            with self.connect() as db:
                db.execute(f"UPDATE settings SET {assignments} WHERE id = 1", tuple(clean.values()))
        return self.settings()

    def add_reading(self, zone_id: int, temperature: Optional[float], moisture: Optional[float], light: Optional[float]) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO readings (zone_id, temperature, moisture, light) VALUES (?, ?, ?, ?)",
                (zone_id, temperature, moisture, light),
            )

    def latest_readings(self) -> Dict[int, Dict[str, Any]]:
        result: Dict[int, Dict[str, Any]] = {}
        with self.connect() as db:
            for zone_id in range(1, ZONE_COUNT + 1):
                row = db.execute(
                    "SELECT temperature, moisture, light, recorded_at FROM readings "
                    "WHERE zone_id = ? ORDER BY id DESC LIMIT 1",
                    (zone_id,),
                ).fetchone()
                result[zone_id] = dict(row) if row else {
                    "temperature": None, "moisture": None, "light": None, "recorded_at": None,
                }
        return result

    def history(self, zone_id: Optional[int] = None, limit: int = 60) -> List[Dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        with self.connect() as db:
            if zone_id is None:
                rows = db.execute(
                    "SELECT zone_id, temperature, moisture, light, recorded_at FROM readings "
                    "ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT zone_id, temperature, moisture, light, recorded_at FROM readings "
                    "WHERE zone_id = ? ORDER BY id DESC LIMIT ?",
                    (zone_id, limit),
                ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def devices(self) -> Dict[int, Dict[str, bool]]:
        with self.connect() as db:
            rows = db.execute("SELECT zone_id, name, enabled FROM zone_devices").fetchall()
        result: Dict[int, Dict[str, bool]] = {z: {d: False for d in DEVICES} for z in range(1, ZONE_COUNT + 1)}
        for row in rows:
            result[row["zone_id"]][row["name"]] = bool(row["enabled"])
        return result

    def set_device(self, zone_id: int, name: str, enabled: bool) -> None:
        if name not in DEVICES:
            raise ValueError(f"Неизвестный исполнитель: {name}")
        with self.connect() as db:
            db.execute(
                "INSERT INTO zone_devices (zone_id, name, enabled, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(zone_id, name) DO UPDATE SET enabled = excluded.enabled, updated_at = excluded.updated_at",
                (zone_id, name, 1 if enabled else 0, _now()),
            )

    def add_log(self, message: str, level: str = "info", zone_id: Optional[int] = None) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO logs (level, zone_id, message) VALUES (?, ?, ?)",
                (level, zone_id, message),
            )

    def logs(self, limit: int = 100, level: Optional[str] = None) -> List[Dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        with self.connect() as db:
            if level and level != "all":
                rows = db.execute(
                    "SELECT id, ts, level, zone_id, message FROM logs WHERE level = ? ORDER BY id DESC LIMIT ?",
                    (level, limit),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT id, ts, level, zone_id, message FROM logs ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(row) for row in rows]

    def clear_logs(self) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM logs")

    def has_recent_log(self, message: str, seconds: int = 120) -> bool:
        with self.connect() as db:
            row = db.execute(
                "SELECT 1 FROM logs WHERE message = ? "
                "AND ts >= strftime('%Y-%m-%dT%H:%M:%fZ','now', ?) LIMIT 1",
                (message, f"-{int(seconds)} seconds"),
            ).fetchone()
        return row is not None

    def purge_history(self, keep_per_zone: int = 500) -> None:
        with self.connect() as db:
            db.execute(
                "DELETE FROM readings WHERE id NOT IN ("
                "  SELECT id FROM (SELECT id, ROW_NUMBER() OVER (PARTITION BY zone_id ORDER BY id DESC) AS rn "
                "  FROM readings) WHERE rn <= ?)",
                (keep_per_zone,),
            )

    def device_command_add(self, zone_id: int, device: str, on: bool,
                           seconds: Optional[float] = None) -> int:
        """Кладёт команду в очередь: её заберёт домашний агент у платы."""
        with self.connect() as db:
            cursor = db.execute(
                "INSERT INTO device_commands (zone_id, device, on_state, seconds) VALUES (?, ?, ?, ?)",
                (int(zone_id), device, 1 if on else 0, seconds),
            )
            return int(cursor.lastrowid or 0)

    def device_commands_pending(self, limit: int = 50,
                                max_age: Optional[float] = None) -> List[Dict[str, Any]]:
        """Отдаёт неподтверждённые команды и помечает их выданными агенту.

        Команды старше max_age секунд закрываются как просроченные: полив,
        который включился бы через час после нажатия кнопки, опаснее пропуска.
        """
        with self.connect() as db:
            if max_age:
                border = _iso(datetime.now(timezone.utc) - timedelta(seconds=float(max_age)))
                db.execute(
                    "UPDATE device_commands SET applied_at = ?, error = ? "
                    "WHERE applied_at IS NULL AND created_at < ?",
                    (_now(), "просрочена: агент не был на связи", border),
                )
            db.execute(
                "UPDATE device_commands SET delivered_at = ? "
                "WHERE applied_at IS NULL AND delivered_at IS NULL",
                (_now(),),
            )
            rows = db.execute(
                "SELECT id, zone_id, device, on_state, seconds, created_at, delivered_at, applied_at, error "
                "FROM device_commands WHERE applied_at IS NULL ORDER BY id LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [_command(row) for row in rows]

    def device_commands_ack(self, applied: Iterable[int],
                            errors: Optional[Dict[Any, str]] = None) -> int:
        """Отмечает команды выполненными: агент применил их к плате либо сообщил об ошибке."""
        problems = {int(key): str(value) for key, value in (errors or {}).items()}
        ids = [int(item) for item in applied] + list(problems)
        if not ids:
            return 0
        stamp = _now()
        with self.connect() as db:
            done = 0
            for command_id in ids:
                cursor = db.execute(
                    "UPDATE device_commands SET applied_at = ?, error = ? WHERE id = ? AND applied_at IS NULL",
                    (stamp, problems.get(command_id, ""), command_id),
                )
                done += cursor.rowcount
        return done

    def device_commands_prune(self, keep_hours: float = 24.0) -> int:
        """Убирает старые выполненные команды, чтобы очередь не росла."""
        border = _iso(datetime.now(timezone.utc) - timedelta(hours=float(keep_hours)))
        with self.connect() as db:
            cursor = db.execute(
                "DELETE FROM device_commands WHERE applied_at IS NOT NULL AND applied_at < ?",
                (border,),
            )
            return cursor.rowcount

    def device_commands(self, limit: int = 20) -> List[Dict[str, Any]]:
        """Последние команды для журнала и диагностики связи с агентом."""
        with self.connect() as db:
            rows = db.execute(
                "SELECT id, zone_id, device, on_state, seconds, created_at, delivered_at, applied_at, error "
                "FROM device_commands ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [_command(row) for row in rows]

    def user_count(self) -> int:
        with self.connect() as db:
            return int(db.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"])

    def create_user(self, username: str, password_hash: str, role: str = "user") -> Dict[str, Any]:
        """Создаёт аккаунт. Логин уже приведён к нижнему регистру вызывающим кодом."""
        with self.connect() as db:
            existing = db.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
            if existing:
                raise ValueError(f"Пользователь «{username}» уже существует")
            inserted = db.execute(
                "INSERT INTO users (username, password_hash, role) VALUES (?, ?, ?)",
                (username, password_hash, role),
            )
            row = db.execute(
                "SELECT id, username, role, created_at FROM users WHERE id = ?", (inserted.lastrowid,)
            ).fetchone()
        return dict(row)

    def list_users(self) -> List[Dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT id, username, role, created_at FROM users ORDER BY id"
            ).fetchall()
        return [dict(row) for row in rows]

    def find_user(self, username: str) -> Optional[Dict[str, Any]]:
        """Строка пользователя вместе с хешем пароля — только для проверки входа."""
        with self.connect() as db:
            row = db.execute(
                "SELECT id, username, password_hash, role, created_at FROM users WHERE username = ?",
                (username,),
            ).fetchone()
        return dict(row) if row else None

    def get_user(self, user_id: int) -> Optional[Dict[str, Any]]:
        with self.connect() as db:
            row = db.execute(
                "SELECT id, username, role, created_at FROM users WHERE id = ?", (user_id,)
            ).fetchone()
        return dict(row) if row else None

    def find_user_by_id(self, user_id: int) -> Optional[Dict[str, Any]]:
        """Строка пользователя вместе с хешем пароля — для проверки смены пароля."""
        with self.connect() as db:
            row = db.execute(
                "SELECT id, username, password_hash, role, created_at FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
        return dict(row) if row else None

    def set_user_password(self, user_id: int, password_hash: str) -> bool:
        with self.connect() as db:
            cursor = db.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, user_id)
            )
            return cursor.rowcount > 0

    def delete_user(self, user_id: int) -> bool:
        with self.connect() as db:
            cursor = db.execute("DELETE FROM users WHERE id = ?", (user_id,))
            return cursor.rowcount > 0

    def create_session(self, user_id: int, token: str, expires_at: datetime) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO auth_sessions (token, user_id, expires_at) VALUES (?, ?, ?)",
                (token, user_id, _iso(expires_at)),
            )

    def session_user(self, token: str) -> Optional[Dict[str, Any]]:
        """Пользователь по действующему (не истёкшему) токену входа."""
        if not token:
            return None
        with self.connect() as db:
            row = db.execute(
                "SELECT u.id, u.username, u.role, u.created_at FROM auth_sessions s "
                "JOIN users u ON u.id = s.user_id "
                "WHERE s.token = ? AND s.expires_at > ?",
                (token, _now()),
            ).fetchone()
        return dict(row) if row else None

    def delete_session(self, token: str) -> None:
        if not token:
            return
        with self.connect() as db:
            db.execute("DELETE FROM auth_sessions WHERE token = ?", (token,))

    def purge_sessions(self) -> None:
        """Удаляет истёкшие токены: вызывается при старте сервера."""
        with self.connect() as db:
            db.execute("DELETE FROM auth_sessions WHERE expires_at <= ?", (_now(),))

    def user_state(self, user_id: int) -> Optional[Dict[str, Any]]:
        """Сохранённое состояние панели пользователя (или None, если не сохранено)."""
        with self.connect() as db:
            row = db.execute(
                "SELECT payload, updated_at FROM user_states WHERE user_id = ?", (user_id,)
            ).fetchone()
        if not row:
            return None
        try:
            payload = json.loads(row["payload"])
        except json.JSONDecodeError:
            return None
        return payload if isinstance(payload, dict) else None

    def save_user_state(self, user_id: int, payload: Dict[str, Any]) -> None:
        text = json.dumps(payload, ensure_ascii=False)
        with self.connect() as db:
            db.execute(
                "INSERT INTO user_states (user_id, payload, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET payload = excluded.payload, "
                "updated_at = excluded.updated_at",
                (user_id, text, _now()),
            )

    def secret_data(self) -> List[Dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT id, name, value, updated_at FROM secret_data ORDER BY name"
            ).fetchall()
        return [dict(row) for row in rows]

    def set_secret_data(self, name: str, value: str) -> Dict[str, Any]:
        with self.connect() as db:
            existing = db.execute("SELECT id FROM secret_data WHERE name = ?", (name,)).fetchone()
            if existing:
                db.execute(
                    "UPDATE secret_data SET value = ?, updated_at = ? WHERE id = ?",
                    (value, _now(), existing["id"]),
                )
                entry_id = existing["id"]
            else:
                entry_id = db.execute(
                    "INSERT INTO secret_data (name, value) VALUES (?, ?)", (name, value)
                ).lastrowid
            row = db.execute(
                "SELECT id, name, value, updated_at FROM secret_data WHERE id = ?", (entry_id,)
            ).fetchone()
        return dict(row)

    def delete_secret_data(self, entry_id: int) -> bool:
        with self.connect() as db:
            cursor = db.execute("DELETE FROM secret_data WHERE id = ?", (entry_id,))
            return cursor.rowcount > 0



# Любой из поддерживаемых бэкендов: SQLite (Database) или PostgreSQL (PostgresDatabase).
DatabaseLike = Union[Database, "PostgresDatabase"]


# Канал к плате: напрямую по COM-порту (ArduinoLink) либо через
# домашнего агента, когда сервер стоит на VPS (RemoteDeviceLink).
DeviceLink = Union["ArduinoLink", "RemoteDeviceLink"]

def open_database(path: str | Path | None = None, dsn: Optional[str] = None) -> DatabaseLike:
    """Выбирает бэкенд: при заданном DSN — PostgreSQL, иначе SQLite-файл."""
    if dsn:
        try:
            from .db_postgres import PostgresDatabase
        except ImportError:
            from db_postgres import PostgresDatabase  # type: ignore

        return PostgresDatabase(dsn)
    if path is None:
        raise ValueError("Не указан ни путь к файлу SQLite (path), ни строка подключения (dsn)")
    return Database(path)
