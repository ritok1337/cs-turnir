"""Расширенный клиент FACEIT Data API v4 (статистика CS2, активность и сводка команды).

Только стандартная библиотека Python 3.9+ и системный curl (с фоллбеком на urllib).
Поддерживает потокобезопасный троттлинг, ретраи на 429/5xx и дисковый кэш (CacheStore).
"""
from __future__ import annotations

import gzip
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Optional

try:
    from app.cache_store import TTL_FACEIT_PROFILE, TTL_FACEIT_STATS
except ImportError:
    from cache_store import TTL_FACEIT_PROFILE, TTL_FACEIT_STATS  # type: ignore

FACEIT_V4_BASE = "https://open.faceit.com/data/v4"
FACEIT_PUBLIC_BASE = "https://www.faceit.com"
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)

DEFAULT_TIMEOUT = 20
DEFAULT_MAX_RETRIES = 3
DEFAULT_BACKOFF_SEC = 2.0

_MAP_ALIASES: dict[str, str] = {
    "mirage": "mirage",
    "inferno": "inferno",
    "nuke": "nuke",
    "overpass": "overpass",
    "ancient": "ancient",
    "anubis": "anubis",
    "vertigo": "vertigo",
    "train": "train",
    "cache": "cache",
    "dust2": "dust2",
    "dust 2": "dust2",
    "dust ii": "dust2",
    "dustii": "dust2",
    "d2": "dust2",
    "cobblestone": "cobblestone",
    "cbble": "cobblestone",
    "tuscan": "tuscan",
    "mills": "mills",
    "thera": "thera",
    "edinburgh": "edinburgh",
    "basalt": "basalt",
    "palais": "palais",
}

_EXCLUDED_MODES = ("2v2", "1v1", "wingman", "aim", "deathmatch", "dm", "retake")


def normalize_map_name(name: str) -> str:
    """Приводит название карты CS2 к единому нижнему регистру (например ``de_Mirage`` -> ``mirage``)."""
    if not isinstance(name, str):
        return ""
    s = name.strip().lower()
    s = re.sub(r"^(?:de_|cs_)", "", s)
    s = re.sub(r"[\s_\-]+", " ", s).strip()
    if not s:
        return ""
    if s in _MAP_ALIASES:
        return _MAP_ALIASES[s]
    compact = s.replace(" ", "")
    if compact in _MAP_ALIASES:
        return _MAP_ALIASES[compact]
    return compact


def _to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(round(value))
    if isinstance(value, str):
        cleaned = value.strip().replace(",", "").replace(" ", "").rstrip("%")
        if not cleaned:
            return default
        try:
            return int(float(cleaned))
        except ValueError:
            return default
    return default


def _to_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = value.strip().replace(" ", "").rstrip("%")
        # Убираем разделитель тысяч только если есть и запятая, и точка
        if "," in cleaned and "." in cleaned:
            cleaned = cleaned.replace(",", "")
        else:
            cleaned = cleaned.replace(",", ".")
        if not cleaned:
            return default
        try:
            return float(cleaned)
        except ValueError:
            return default
    return default


def _to_winrate(value: Any, *, is_percent: bool = False) -> float:
    """Нормализует винрейт к доле [0.0, 1.0] (принимает и 0.58, и 58 / '58%')."""
    explicit_pct = is_percent or (isinstance(value, str) and "%" in value)
    val = _to_float(value, -1.0)
    if val < 0.0:
        return 0.0
    if explicit_pct or val > 1.0:
        val = val / 100.0
    return round(max(0.0, min(1.0, val)), 4)


class RateLimiter:
    """Потокобезопасный троттлер запросов."""

    def __init__(
        self,
        min_interval: float = 0.15,
        monotonic_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.min_interval = max(0.0, float(min_interval))
        self._monotonic = monotonic_fn
        self._sleep = sleep_fn
        self._lock = threading.Lock()
        self._last_ts = 0.0

    def wait(self) -> None:
        """Ждёт, чтобы с прошлого запроса прошло не меньше ``min_interval`` секунд."""
        with self._lock:
            now = self._monotonic()
            if self._last_ts > 0.0:
                delta = self.min_interval - (now - self._last_ts)
                if delta > 0:
                    self._sleep(delta)
            self._last_ts = self._monotonic()


_V4_THROTTLER = RateLimiter(min_interval=0.15)
_PUBLIC_THROTTLER = RateLimiter(min_interval=0.35)
_NO_CURL: list[int] = []


def _urllib_get(
    url: str,
    headers: Optional[dict[str, str]] = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> tuple[int, str]:
    req_headers = {"User-Agent": BROWSER_UA, "Accept-Encoding": "gzip"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = int(resp.status)
            data = resp.read()
            enc = resp.headers.get("Content-Encoding")
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        data = exc.read()
        enc = exc.headers.get("Content-Encoding")
    except Exception:
        return 0, ""
    if enc == "gzip":
        try:
            data = gzip.decompress(data)
        except OSError:
            pass
    return code, data.decode("utf-8", "replace")


def http_get(
    url: str,
    headers: Optional[dict[str, str]] = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> tuple[int, str]:
    """Выполняет GET через curl (передавая заголовки через stdin), с фоллбеком на urllib."""
    if _NO_CURL:
        return _urllib_get(url, headers=headers, timeout=timeout)
    kw: dict[str, Any] = {"creationflags": 0x08000000} if os.name == "nt" else {}
    cmd = [
        "curl", "-s", "-L", "--compressed",
        "--max-time", str(timeout),
        "-A", BROWSER_UA,
    ]
    stdin_bytes: Optional[bytes] = None
    if headers:
        cmd += ["-H", "@-"]
        stdin_bytes = "".join(f"{k}: {v}\n" for k, v in headers.items()).encode("utf-8")
    cmd += ["-w", "\n%{http_code}", url]
    try:
        proc = subprocess.run(cmd, input=stdin_bytes, capture_output=True, **kw)
    except FileNotFoundError:
        _NO_CURL.append(1)
        return _urllib_get(url, headers=headers, timeout=timeout)
    except OSError:
        return _urllib_get(url, headers=headers, timeout=timeout)

    out = proc.stdout.decode("utf-8", "replace")
    body, _, code_str = out.rpartition("\n")
    try:
        return int(code_str), body
    except ValueError:
        return 0, body


def _request_json_with_retry(
    url: str,
    headers: Optional[dict[str, str]] = None,
    *,
    timeout: int = DEFAULT_TIMEOUT,
    max_retries: int = DEFAULT_MAX_RETRIES,
    backoff_sec: float = DEFAULT_BACKOFF_SEC,
    throttler: Optional[RateLimiter] = None,
    http_get_fn: Optional[Callable[..., tuple[int, str]]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Optional[dict[str, Any]]:
    """Делает GET-запрос через троттлер с ретраями на 429, 5xx и сетевые обрывы."""
    getter = http_get_fn or http_get
    limiter = throttler or _V4_THROTTLER
    attempts = max(1, int(max_retries))

    for attempt in range(attempts):
        limiter.wait()
        try:
            code, body = getter(url, headers=headers, timeout=timeout)
        except Exception:
            code, body = 0, ""

        if code == 200:
            try:
                parsed = json.loads(body)
                return parsed if isinstance(parsed, dict) else None
            except ValueError:
                return None

        # Постоянные клиентские ошибки — не повторяем
        if code in (400, 401, 403, 404, 422):
            return None

        # 429, 5xx или сетевой сбой (code == 0) — повторяем с экспоненциальной задержкой
        if (code == 429 or code >= 500 or code == 0) and attempt + 1 < attempts:
            wait = backoff_sec * (2 ** attempt)
            if code == 429:
                wait = max(wait, backoff_sec * 2)
            sleep_fn(wait)
            continue

        return None

    return None


def parse_cs2_stats(payload: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Разбирает ответ FACEIT ``/players/{id}/stats/cs2`` в компактную нормализованную структуру."""
    if not isinstance(payload, dict):
        return None
    lifetime = payload.get("lifetime")
    if not isinstance(lifetime, dict):
        lifetime = {}

    matches = _to_int(lifetime.get("Matches"), 0)
    wins = _to_int(lifetime.get("Wins"), 0)

    if "Win Rate %" in lifetime and lifetime.get("Win Rate %") not in (None, ""):
        winrate = _to_winrate(lifetime.get("Win Rate %"), is_percent=True)
    elif matches > 0 and wins >= 0:
        winrate = round(max(0.0, min(1.0, wins / matches)), 4)
    else:
        winrate = 0.0

    kd_raw = lifetime.get("Average K/D Ratio")
    if kd_raw in (None, ""):
        kd_raw = lifetime.get("K/D Ratio")
    kd = round(max(0.0, _to_float(kd_raw, 0.0)), 3)

    # Агрегируем карты по нормализованным именам (учитываем возможные дубли de_mirage / Mirage)
    map_acc: dict[str, list[float]] = {}  # map -> [total_matches, weighted_wins]
    segments = payload.get("segments")
    if isinstance(segments, list):
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            seg_type = str(seg.get("type") or "").strip().lower()
            if seg_type and seg_type != "map":
                continue
            mode = str(seg.get("mode") or "").strip().lower()
            if mode and any(bad in mode for bad in _EXCLUDED_MODES):
                continue

            raw_label = seg.get("label") or seg.get("name") or ""
            map_key = normalize_map_name(str(raw_label))
            if not map_key:
                continue

            st = seg.get("stats")
            if not isinstance(st, dict):
                continue

            m_matches = _to_int(st.get("Matches"), 0)
            if m_matches <= 0:
                continue

            if "Win Rate %" in st and st.get("Win Rate %") not in (None, ""):
                m_wr = _to_winrate(st.get("Win Rate %"), is_percent=True)
            elif "Wins" in st:
                m_wins = _to_int(st.get("Wins"), 0)
                m_wr = max(0.0, min(1.0, m_wins / m_matches))
            else:
                m_wr = 0.0

            acc = map_acc.setdefault(map_key, [0.0, 0.0])
            acc[0] += m_matches
            acc[1] += m_matches * m_wr

    maps: dict[str, dict[str, Any]] = {}
    for map_key, (m_total, w_sum) in sorted(map_acc.items(), key=lambda kv: -kv[1][0]):
        total_int = int(round(m_total))
        if total_int > 0:
            maps[map_key] = {
                "matches": total_int,
                "winrate": round(max(0.0, min(1.0, w_sum / m_total)), 4),
            }

    return {
        "matches": matches,
        "winrate": winrate,
        "kd": kd,
        "maps": maps,
    }


def fetch_player_cs2_stats(
    player_id: str,
    api_key: str,
    cache: Any = None,
    *,
    timeout: int = DEFAULT_TIMEOUT,
    max_retries: int = DEFAULT_MAX_RETRIES,
    throttler: Optional[RateLimiter] = None,
    http_get_fn: Optional[Callable[..., tuple[int, str]]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Optional[dict[str, Any]]:
    """Загружает и разбирает статистику CS2 игрока из FACEIT Data API v4 ``/players/{id}/stats/cs2``.

    Возвращает словарь вида:
    ``{"matches": int, "winrate": float, "kd": float, "maps": {"mirage": {"matches": int, "winrate": float}}}``
    либо ``None``, если нет ключа, игрок не найден или API недоступен.
    """
    pid = (player_id or "").strip()
    key = (api_key or "").strip()
    if not pid or not key:
        return None

    cache_key = f"faceit:v4:cs2_stats:{pid}"
    if cache is not None:
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

    url = f"{FACEIT_V4_BASE}/players/{urllib.parse.quote(pid)}/stats/cs2"
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    payload = _request_json_with_retry(
        url,
        headers=headers,
        timeout=timeout,
        max_retries=max_retries,
        throttler=throttler or _V4_THROTTLER,
        http_get_fn=http_get_fn,
        sleep_fn=sleep_fn,
    )
    parsed = parse_cs2_stats(payload)
    if parsed is not None and cache is not None:
        cache.set(cache_key, parsed, ttl_sec=TTL_FACEIT_STATS)
    return parsed


def _normalize_timestamp(ts: Any) -> Optional[int]:
    if isinstance(ts, bool) or ts is None:
        return None
    try:
        val = float(ts)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    # Если переданы миллисекунды
    if val > 1e12:
        val /= 1000.0
    return int(val)


def _player_match_result(item: dict[str, Any], player_id: str) -> Optional[bool]:
    """Определяет исход матча для ``player_id``: True (победа), False (поражение), None (неизвестно)."""
    status = str(item.get("status") or "").strip().lower()
    if status in ("cancelled", "aborted", "configured", "ongoing"):
        return None

    results = item.get("results")
    if not isinstance(results, dict):
        return None
    winner = results.get("winner")
    if not isinstance(winner, str) or not winner:
        return None

    teams = item.get("teams")
    if not isinstance(teams, dict):
        return None

    pid_lower = player_id.lower()
    player_faction: Optional[str] = None
    for faction_key, faction_data in teams.items():
        if not isinstance(faction_data, dict):
            continue
        players = faction_data.get("players")
        if not isinstance(players, list):
            continue
        for p in players:
            if isinstance(p, dict) and str(p.get("player_id") or "").lower() == pid_lower:
                player_faction = faction_key
                break
        if player_faction:
            break

    if not player_faction:
        return None
    return player_faction == winner


def parse_player_activity(
    payload: Optional[dict[str, Any]],
    player_id: str,
    now_ts: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    """Вычисляет метрики активности и свежей формы по ответу ``/players/{id}/history``."""
    if not isinstance(payload, dict):
        return None
    items = payload.get("items")
    if not isinstance(items, list):
        return None

    now = float(time.time() if now_ts is None else now_ts)
    cutoff_30d = now - 30 * 86400

    timestamps: list[int] = []
    recent_30d = 0
    decided = 0
    wins = 0

    for it in items:
        if not isinstance(it, dict):
            continue
        ts = _normalize_timestamp(it.get("finished_at")) or _normalize_timestamp(it.get("started_at"))
        if ts is not None:
            timestamps.append(ts)
            if ts >= cutoff_30d:
                recent_30d += 1

        outcome = _player_match_result(it, player_id)
        if outcome is not None:
            decided += 1
            if outcome:
                wins += 1

    last_match_ts = max(timestamps) if timestamps else None
    stale_days = (
        round(max(0.0, (now - last_match_ts) / 86400.0), 1)
        if last_match_ts is not None
        else None
    )
    recent_winrate = round(wins / decided, 4) if decided > 0 else None

    return {
        "last_match_ts": last_match_ts,
        "stale_days": stale_days,
        "recent_matches_30d": recent_30d,
        "recent_winrate": recent_winrate,
        "sample_size": decided,
    }


def fetch_player_activity(
    player_id: str,
    api_key: str,
    cache: Any = None,
    *,
    limit: int = 20,
    now_ts: Optional[float] = None,
    timeout: int = DEFAULT_TIMEOUT,
    max_retries: int = DEFAULT_MAX_RETRIES,
    throttler: Optional[RateLimiter] = None,
    http_get_fn: Optional[Callable[..., tuple[int, str]]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Optional[dict[str, Any]]:
    """Забирает историю последних матчей (``/players/{id}/history``, limit=20) и считает активность.

    Возвращает словарь:
    ``{"last_match_ts": int | None, "stale_days": float | None, "recent_matches_30d": int,
       "recent_winrate": float | None, "sample_size": int}``
    либо ``None`` при ошибке запроса / отсутствии ключа.
    """
    pid = (player_id or "").strip()
    key = (api_key or "").strip()
    if not pid or not key:
        return None

    lim = max(1, min(100, int(limit)))
    now = float(time.time() if now_ts is None else now_ts)
    cache_key = f"faceit:v4:activity:{pid}:{lim}"

    if cache is not None:
        cached = cache.get(cache_key)
        if isinstance(cached, dict):
            result = dict(cached)
            last_ts = result.get("last_match_ts")
            if isinstance(last_ts, (int, float)):
                result["stale_days"] = round(max(0.0, (now - float(last_ts)) / 86400.0), 1)
            return result

    qs = urllib.parse.urlencode({"game": "cs2", "limit": str(lim)})
    url = f"{FACEIT_V4_BASE}/players/{urllib.parse.quote(pid)}/history?{qs}"
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    payload = _request_json_with_retry(
        url,
        headers=headers,
        timeout=timeout,
        max_retries=max_retries,
        throttler=throttler or _V4_THROTTLER,
        http_get_fn=http_get_fn,
        sleep_fn=sleep_fn,
    )
    parsed = parse_player_activity(payload, pid, now_ts=now)
    if parsed is not None and cache is not None:
        cache.set(cache_key, parsed, ttl_sec=TTL_FACEIT_STATS)
    return parsed


def fetch_public_player_profile(
    player_id: Optional[str] = None,
    nickname: Optional[str] = None,
    cache: Any = None,
    *,
    timeout: int = 15,
    max_retries: int = DEFAULT_MAX_RETRIES,
    throttler: Optional[RateLimiter] = None,
    http_get_fn: Optional[Callable[..., tuple[int, str]]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Optional[dict[str, Any]]:
    """Загружает публичный профиль FACEIT (без API-ключа) с кэшем на 12 часов."""
    pid = (player_id or "").strip()
    nick = (nickname or "").strip()
    if not pid and not nick:
        return None

    cache_key = f"faceit:pub:id:{pid}" if pid else f"faceit:pub:nick:{nick.lower()}"
    if cache is not None:
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

    if pid:
        url = f"{FACEIT_PUBLIC_BASE}/api/users/v1/users/{urllib.parse.quote(pid)}"
    else:
        url = f"{FACEIT_PUBLIC_BASE}/api/users/v1/nicknames/{urllib.parse.quote(nick)}"

    data = _request_json_with_retry(
        url,
        headers={"Accept": "application/json"},
        timeout=timeout,
        max_retries=max_retries,
        throttler=throttler or _PUBLIC_THROTTLER,
        http_get_fn=http_get_fn,
        sleep_fn=sleep_fn,
    )
    payload = data.get("payload") if isinstance(data, dict) else None
    if not isinstance(payload, dict):
        return None

    cs2 = (payload.get("games") or {}).get("cs2") or {}
    profile = {
        "faceit_id": payload.get("id"),
        "faceit_nick": payload.get("nickname"),
        "elo": cs2.get("faceit_elo"),
        "level": cs2.get("skill_level"),
    }
    if cache is not None:
        cache.set(cache_key, profile, ttl_sec=TTL_FACEIT_PROFILE)
    return profile


def _extract_player_stale_days(player: dict[str, Any]) -> Optional[float]:
    raw = player.get("stale_days")
    if raw is None and isinstance(player.get("activity"), dict):
        raw = player["activity"].get("stale_days")
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _extract_player_maps(player: dict[str, Any]) -> dict[str, Any]:
    for candidate in (
        player.get("faceit_maps"),
        (player.get("cs2_stats") or {}).get("maps") if isinstance(player.get("cs2_stats"), dict) else None,
        player.get("maps"),
    ):
        if isinstance(candidate, dict) and candidate:
            return candidate
    return {}


def summarize_team_faceit(players: list[dict[str, Any]]) -> dict[str, Any]:
    """Формирует компактную FACEIT-сводку по команде.

    Учитывает только основных (``not bench``) и подтверждённых (``verified != False``) игроков.
    Возвращает:
    ``elo_avg``, ``elo_min``, ``elo_max``, ``found_count``, ``total_count``,
    ``stale_60d_count``, ``stale_90d_count``, ``maps`` (агрегированный маппул).
    """
    elos: list[float] = []
    total_active = 0
    stale_60d = 0
    stale_90d = 0
    # map_key -> [total_matches, weighted_winrate_sum, players_count]
    map_acc: dict[str, list[float]] = {}

    for p in players or []:
        if not isinstance(p, dict):
            continue
        if p.get("bench"):
            continue
        total_active += 1

        verified = p.get("verified", True)
        if not verified:
            continue

        elo = p.get("elo")
        if isinstance(elo, (int, float)) and not isinstance(elo, bool):
            elos.append(float(elo))

        stale = _extract_player_stale_days(p)
        if stale is not None:
            if stale > 60:
                stale_60d += 1
            if stale > 90:
                stale_90d += 1

        p_maps = _extract_player_maps(p)
        for raw_map, stats in p_maps.items():
            if not isinstance(stats, dict):
                continue
            m_key = normalize_map_name(str(raw_map))
            if not m_key:
                continue
            m_matches = _to_int(stats.get("matches", stats.get("played", 0)), 0)
            if m_matches <= 0:
                continue
            m_wr = _to_winrate(stats.get("winrate", stats.get("win_rate", 0.0)))
            acc = map_acc.setdefault(m_key, [0.0, 0.0, 0.0])
            acc[0] += m_matches
            acc[1] += m_matches * m_wr
            acc[2] += 1.0

    elo_avg = round(sum(elos) / len(elos), 1) if elos else None
    elo_min = int(round(min(elos))) if elos else None
    elo_max = int(round(max(elos))) if elos else None

    aggregated_maps: dict[str, dict[str, Any]] = {}
    for m_key, (m_total, w_sum, p_cnt) in sorted(map_acc.items(), key=lambda kv: -kv[1][0]):
        if m_total > 0:
            aggregated_maps[m_key] = {
                "matches": int(round(m_total)),
                "winrate": round(max(0.0, min(1.0, w_sum / m_total)), 4),
                "players": int(p_cnt),
            }

    return {
        "elo_avg": elo_avg,
        "elo_min": elo_min,
        "elo_max": elo_max,
        "found_count": len(elos),
        "total_count": total_active,
        "stale_60d_count": stale_60d,
        "stale_90d_count": stale_90d,
        "maps": aggregated_maps,
    }


def enrich_players_faceit(
    players: list[dict[str, Any]],
    api_key: str,
    cache: Any = None,
    *,
    now_ts: Optional[float] = None,
    http_get_fn: Optional[Callable[..., tuple[int, str]]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> list[dict[str, Any]]:
    """Обогащает копию списка игроков статистикой CS2 и активностью FACEIT Data API v4."""
    enriched: list[dict[str, Any]] = []
    for p in players or []:
        item = dict(p)
        pid = item.get("faceit_id")
        if pid and api_key and not item.get("bench"):
            stats = fetch_player_cs2_stats(
                pid, api_key, cache=cache, http_get_fn=http_get_fn, sleep_fn=sleep_fn
            )
            if stats is not None:
                item["cs2_stats"] = stats
                item["faceit_maps"] = stats.get("maps", {})
            act = fetch_player_activity(
                pid,
                api_key,
                cache=cache,
                now_ts=now_ts,
                http_get_fn=http_get_fn,
                sleep_fn=sleep_fn,
            )
            if act is not None:
                item["activity"] = act
                item["stale_days"] = act.get("stale_days")
                item["recent_matches_30d"] = act.get("recent_matches_30d")
                item["recent_winrate"] = act.get("recent_winrate")
        enriched.append(item)
    return enriched
