"""Потокобезопасный дисковый кэш (SQLite) с поддержкой TTL и безопасным фоллбеком в память.

Только стандартная библиотека Python 3.9+ (никаких сторонних пакетов).
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
from typing import Any, Callable, Optional

# Рекомендуемые TTL (в секундах) для разных источников данных
TTL_FACEIT_PROFILE = 12 * 3600      # 12 часов — профили игроков FACEIT (Elo, друзья)
TTL_LIQUIPEDIA = 24 * 3600          # 24 часа — страницы Liquipedia
TTL_FACEIT_STATS = 6 * 3600         # 6 часов — статистика CS2 и история матчей FACEIT
TTL_VRS = 24 * 3600                 # 24 часа — рейтинг Valve Regional Standings (GitHub)
TTL_DEFAULT = 6 * 3600              # 6 часов по умолчанию

_MISSING = object()


def default_cache_path() -> str:
    """Возвращает путь по умолчанию к файлу SQLite-кэша.

    Приоритет:
    1. Переменная окружения ``CS_ELO_CACHE`` (файл или папка).
    2. Папка ``.cache/cache.sqlite`` внутри каталога результатов (``CS_ELO_RESULTS``,
       ``~/Documents/CS Elo`` в собранном .exe/.app или ``results/`` рядом с кодом).
    """
    env_cache = os.environ.get("CS_ELO_CACHE", "").strip()
    if env_cache:
        if env_cache.endswith(os.sep) or os.path.isdir(env_cache):
            return os.path.join(env_cache, "cache.sqlite")
        return env_cache

    env_results = os.environ.get("CS_ELO_RESULTS", "").strip()
    if env_results:
        base_dir = env_results
    elif getattr(sys, "frozen", False):
        base_dir = os.path.join(os.path.expanduser("~"), "Documents", "CS Elo")
    else:
        app_dir = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
        root_dir = os.path.dirname(app_dir)
        if os.access(root_dir, os.W_OK):
            base_dir = os.path.join(root_dir, "results")
        else:
            base_dir = os.path.join(os.path.expanduser("~"), "Documents", "CS Elo")

    return os.path.join(base_dir, ".cache", "cache.sqlite")


class CacheStore:
    """Потокобезопасный key-value кэш на SQLite с TTL и фоллбеком в память.

    Если файл БД недоступен для записи или повреждён, автоматически переключается
    на in-memory словарь, не прерывая работу приложения.
    """

    def __init__(
        self,
        db_path: Optional[str] = None,
        default_ttl: float = TTL_DEFAULT,
        time_fn: Callable[[], float] = time.time,
    ) -> None:
        self.db_path = db_path if db_path is not None else default_cache_path()
        self.default_ttl = float(default_ttl)
        self._time = time_fn
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._memory: dict[str, tuple[float, str]] = {}
        self._backend = "memory"
        self._hits = 0
        self._misses = 0
        self._sets = 0
        self._init_db()

    def _init_db(self) -> None:
        with self._lock:
            try:
                if self.db_path != ":memory:":
                    parent = os.path.dirname(os.path.abspath(self.db_path))
                    if parent:
                        os.makedirs(parent, exist_ok=True)
                conn = sqlite3.connect(
                    self.db_path,
                    timeout=10.0,
                    check_same_thread=False,
                )
                try:
                    if self.db_path != ":memory:":
                        conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("PRAGMA synchronous=NORMAL")
                    conn.execute("PRAGMA busy_timeout=5000")
                except sqlite3.Error:
                    pass
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS cache (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        expires_at REAL NOT NULL,
                        updated_at REAL NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_cache_expires ON cache (expires_at)"
                )
                conn.commit()
                self._conn = conn
                self._backend = "sqlite"
            except (sqlite3.Error, OSError):
                self._fallback_to_memory()

    def _fallback_to_memory(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None
        self._backend = "memory"

    def _sql_fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        assert self._conn is not None
        cur = self._conn.execute(sql, params)
        try:
            return cur.fetchone()
        finally:
            cur.close()

    def _sql_write(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        assert self._conn is not None
        cur = self._conn.execute(sql, params)
        try:
            rowcount = int(cur.rowcount)
        finally:
            cur.close()
        self._conn.commit()
        return rowcount

    def get(self, key: str, default: Any = None) -> Any:
        """Возвращает значение по ключу, если оно существует и не истекло, иначе ``default``."""
        if not isinstance(key, str) or not key:
            return default
        with self._lock:
            now = float(self._time())
            if self._backend == "sqlite" and self._conn is not None:
                try:
                    row = self._sql_fetchone(
                        "SELECT value, expires_at FROM cache WHERE key = ?",
                        (key,),
                    )
                    if row is None:
                        self._misses += 1
                        return default
                    raw_value, expires_at = row
                    if expires_at <= now:
                        self._sql_write("DELETE FROM cache WHERE key = ?", (key,))
                        self._misses += 1
                        return default
                    try:
                        parsed = json.loads(raw_value)
                    except (ValueError, TypeError):
                        self._sql_write("DELETE FROM cache WHERE key = ?", (key,))
                        self._misses += 1
                        return default
                    self._hits += 1
                    return parsed
                except sqlite3.Error:
                    self._fallback_to_memory()

            entry = self._memory.get(key)
            if entry is None:
                self._misses += 1
                return default
            expires_at, raw_value = entry
            if expires_at <= now:
                self._memory.pop(key, None)
                self._misses += 1
                return default
            try:
                parsed = json.loads(raw_value)
            except (ValueError, TypeError):
                self._memory.pop(key, None)
                self._misses += 1
                return default
            self._hits += 1
            return parsed

    def set(self, key: str, value: Any, ttl_sec: Optional[float] = None) -> bool:
        """Сохраняет JSON-сериализуемое значение по ключу с указанным TTL (в секундах)."""
        if not isinstance(key, str) or not key:
            return False
        ttl = self.default_ttl if ttl_sec is None else float(ttl_sec)
        try:
            raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            return False

        with self._lock:
            if ttl <= 0:
                self.delete(key)
                return False
            now = float(self._time())
            expires_at = now + ttl
            if self._backend == "sqlite" and self._conn is not None:
                try:
                    self._sql_write(
                        """
                        INSERT OR REPLACE INTO cache (key, value, expires_at, updated_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (key, raw, expires_at, now),
                    )
                    self._sets += 1
                    return True
                except sqlite3.Error:
                    self._fallback_to_memory()

            self._memory[key] = (expires_at, raw)
            self._sets += 1
            return True

    def delete(self, key: str) -> bool:
        """Удаляет запись по ключу. Возвращает True, если запись была удалена."""
        if not isinstance(key, str) or not key:
            return False
        with self._lock:
            if self._backend == "sqlite" and self._conn is not None:
                try:
                    return self._sql_write("DELETE FROM cache WHERE key = ?", (key,)) > 0
                except sqlite3.Error:
                    self._fallback_to_memory()
            return self._memory.pop(key, None) is not None

    def clear_expired(self) -> int:
        """Удаляет все просроченные записи и возвращает количество удалённых."""
        with self._lock:
            now = float(self._time())
            if self._backend == "sqlite" and self._conn is not None:
                try:
                    return max(0, self._sql_write("DELETE FROM cache WHERE expires_at <= ?", (now,)))
                except sqlite3.Error:
                    self._fallback_to_memory()

            expired_keys = [k for k, (exp, _) in self._memory.items() if exp <= now]
            for k in expired_keys:
                self._memory.pop(k, None)
            return len(expired_keys)

    def clear(self) -> int:
        """Полностью очищает кэш и возвращает количество удалённых записей."""
        with self._lock:
            if self._backend == "sqlite" and self._conn is not None:
                try:
                    return max(0, self._sql_write("DELETE FROM cache"))
                except sqlite3.Error:
                    self._fallback_to_memory()
            n = len(self._memory)
            self._memory.clear()
            return n

    def stats(self) -> dict[str, Any]:
        """Возвращает статистику кэша (бэкенд, число активных/истёкших записей, hits/misses)."""
        with self._lock:
            now = float(self._time())
            total = 0
            active = 0
            db_bytes = 0
            if self._backend == "sqlite" and self._conn is not None:
                try:
                    row = self._sql_fetchone(
                        "SELECT COUNT(*), SUM(CASE WHEN expires_at > ? THEN 1 ELSE 0 END) FROM cache",
                        (now,),
                    )
                    total = int(row[0] or 0)
                    active = int(row[1] or 0)
                    if self.db_path != ":memory:" and os.path.exists(self.db_path):
                        db_bytes = os.path.getsize(self.db_path)
                except (sqlite3.Error, OSError):
                    self._fallback_to_memory()
                    total = len(self._memory)
                    active = sum(1 for exp, _ in self._memory.values() if exp > now)
            else:
                total = len(self._memory)
                active = sum(1 for exp, _ in self._memory.values() if exp > now)

            return {
                "backend": self._backend,
                "path": self.db_path,
                "total": total,
                "active": active,
                "expired": max(0, total - active),
                "hits": self._hits,
                "misses": self._misses,
                "sets": self._sets,
                "db_bytes": db_bytes,
            }

    def close(self) -> None:
        """Закрывает соединение с SQLite."""
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None

    def __enter__(self) -> "CacheStore":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


_DEFAULT_CACHE: Optional[CacheStore] = None
_DEFAULT_CACHE_LOCK = threading.Lock()


def get_default_cache() -> CacheStore:
    """Возвращает общий потокобезопасный экземпляр ``CacheStore``."""
    global _DEFAULT_CACHE
    with _DEFAULT_CACHE_LOCK:
        if _DEFAULT_CACHE is None:
            _DEFAULT_CACHE = CacheStore()
        return _DEFAULT_CACHE
