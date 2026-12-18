"""Модуль работы со статистикой HLTV (без обхода Cloudflare/антиботов) и открытым рейтингом Valve (VRS).

Возможности:
- Единая структура ``HltvTeamStats`` и нормализатор ``normalize_hltv_dict``;
- Умный парсер ``parse_hltv_text`` для копипаста со страниц HLTV и коротких ручных заметок;
- Генератор быстрых ссылок ``build_research_links`` (HLTV, Bo3.gg, Liquipedia);
- Безопасный загрузчик официального рейтинга Valve Regional Standings (VRS) с GitHub
  ``ValveSoftware/counter-strike_regional_standings`` (кэш 24ч, тихий фоллбек без сети).

Только стандартная библиотека Python 3.9+.
"""
from __future__ import annotations

import datetime
import json
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

try:
    from app.cache_store import TTL_VRS
    from app.faceit_stats import http_get as _default_http_get
    from app.faceit_stats import normalize_map_name
except ImportError:
    from cache_store import TTL_VRS  # type: ignore
    from faceit_stats import http_get as _default_http_get  # type: ignore
    from faceit_stats import normalize_map_name  # type: ignore

VALID_STANDIN_INFO = ("none", "rifle", "igl_or_awp", "unknown")

KNOWN_CS2_MAPS = (
    "mirage",
    "inferno",
    "nuke",
    "overpass",
    "ancient",
    "anubis",
    "vertigo",
    "dust2",
    "train",
    "cache",
    "cobblestone",
)

_MAP_PATTERN = re.compile(
    r"(?i)\b(?:de_|cs_)?("
    r"mirage|inferno|nuke|overpass|ancient|anubis|vertigo|"
    r"dust\s*2|dust\s*ii|d2|train|cache|cobblestone|cbble"
    r")\b"
)

_VRS_API_ROOT = "https://api.github.com/repos/ValveSoftware/counter-strike_regional_standings/contents/live"
_VRS_RAW_FALLBACK = "https://raw.githubusercontent.com/ValveSoftware/counter-strike_regional_standings/main"


@dataclass
class HltvTeamStats:
    """Единая структура HLTV-статистики команды для аналитической модели."""

    rank: Optional[int] = None
    avg_rating: Optional[float] = None
    recent_form: list[str] = field(default_factory=list)
    maps: dict[str, dict[str, Any]] = field(default_factory=dict)
    standin_info: str = "none"
    matches_together: Optional[int] = None
    source_url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "avg_rating": self.avg_rating,
            "recent_form": list(self.recent_form),
            "maps": {
                k: {"played": int(v["played"]), "winrate": float(v["winrate"])}
                for k, v in self.maps.items()
            },
            "standin_info": self.standin_info,
            "matches_together": self.matches_together,
            "source_url": self.source_url,
        }

    @classmethod
    def from_dict(cls, data: Optional[dict[str, Any]]) -> "HltvTeamStats":
        norm = normalize_hltv_dict(data or {})
        return cls(**norm)


def _parse_int_opt(value: Any, min_val: int = 0, max_val: int = 100000) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        res = value
    elif isinstance(value, float):
        res = int(round(value))
    elif isinstance(value, str):
        m = re.search(r"-?\d+", value.replace(",", "").replace(" ", ""))
        if not m:
            return None
        res = int(m.group(0))
    else:
        return None
    if res < min_val or res > max_val:
        return None
    return res


def _parse_float_opt(value: Any, min_val: float, max_val: float) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        res = float(value)
    elif isinstance(value, str):
        cleaned = value.strip().replace(" ", "").rstrip("%")
        if "," in cleaned and "." in cleaned:
            cleaned = cleaned.replace(",", "")
        else:
            cleaned = cleaned.replace(",", ".")
        try:
            res = float(cleaned)
        except ValueError:
            return None
    else:
        return None
    if res < min_val or res > max_val:
        return None
    return res


def _normalize_winrate(value: Any, *, is_percent: bool = False) -> Optional[float]:
    explicit_pct = is_percent or (isinstance(value, str) and "%" in value)
    raw = _parse_float_opt(value, 0.0, 100.0)
    if raw is None:
        return None
    if explicit_pct or raw > 1.0:
        raw /= 100.0
    return round(max(0.0, min(1.0, raw)), 4)


def _normalize_form(value: Any) -> list[str]:
    if value is None:
        return []
    tokens: list[str] = []
    if isinstance(value, str):
        s = value.strip().upper()
        # Разбиваем по разделителям или по буквам
        parts = re.split(r"[\s,\-–/|;]+", s)
        for part in parts:
            if not part:
                continue
            if part in ("W", "WIN", "В", "1"):
                tokens.append("W")
            elif part in ("L", "LOSS", "LOSE", "П", "0"):
                tokens.append("L")
            elif re.fullmatch(r"[WLВП]+", part):
                for ch in part:
                    tokens.append("W" if ch in ("W", "В") else "L")
    elif isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, bool):
                tokens.append("W" if item else "L")
            elif isinstance(item, (int, float)):
                if item == 1:
                    tokens.append("W")
                elif item == 0:
                    tokens.append("L")
            elif isinstance(item, str):
                tokens.extend(_normalize_form(item))
    return tokens[:20]


def _normalize_standin(value: Any) -> str:
    if value is None:
        return "none"
    s = str(value).strip().lower()
    if not s or s in ("none", "no", "false", "0", "нет", "full", "без замен"):
        return "none"
    if s in ("igl_or_awp", "igl", "awp", "awper", "sniper", "captain", "капитан", "снайпер", "авп"):
        return "igl_or_awp"
    if s in ("rifle", "rifler", "entry", "lurk", "lurker", "support", "рифлер"):
        return "rifle"
    if any(k in s for k in ("igl", "awp", "sniper", "captain", "капитан", "снайпер", "авп")):
        return "igl_or_awp"
    if any(k in s for k in ("rifle", "entry", "lurk", "support", "рифлер")):
        return "rifle"
    return "unknown"


def normalize_hltv_dict(data: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Валидирует и приводит словарь HLTV-статистики к единой схеме ``HltvTeamStats``."""
    if not isinstance(data, dict):
        data = {}

    rank_raw = data.get("rank")
    if rank_raw is None:
        rank_raw = data.get("world_rank", data.get("hltv_rank", data.get("vrs_rank")))
    rank = _parse_int_opt(rank_raw, min_val=1, max_val=5000)

    rating_raw = data.get("avg_rating")
    if rating_raw is None:
        rating_raw = data.get("rating", data.get("rating_2", data.get("rating_2_1")))
    avg_rating_val = _parse_float_opt(rating_raw, min_val=0.30, max_val=2.50)
    avg_rating = round(avg_rating_val, 3) if avg_rating_val is not None else None

    form_raw = data.get("recent_form")
    if form_raw is None:
        form_raw = data.get("form")
    recent_form = _normalize_form(form_raw)

    maps_out: dict[str, dict[str, Any]] = {}
    raw_maps = data.get("maps")
    if isinstance(raw_maps, dict):
        for raw_name, m_val in raw_maps.items():
            m_key = normalize_map_name(str(raw_name))
            if not m_key:
                continue
            if isinstance(m_val, dict):
                played_raw = m_val.get(
                    "played",
                    m_val.get("matches", m_val.get("maps", m_val.get("count", 0))),
                )
                played = _parse_int_opt(played_raw, min_val=0, max_val=10000)
                wr_raw = m_val.get("winrate", m_val.get("win_rate", m_val.get("wr")))
                wr = _normalize_winrate(wr_raw)
                if wr is None:
                    continue
                maps_out[m_key] = {
                    "played": 0 if played is None else played,
                    "winrate": wr,
                }
            elif isinstance(m_val, (int, float, str)):
                wr = _normalize_winrate(m_val)
                if wr is not None:
                    maps_out[m_key] = {"played": 0, "winrate": wr}

    standin_raw = data.get("standin_info")
    if standin_raw is None:
        standin_raw = data.get("standin", data.get("stand_in"))
    standin_info = _normalize_standin(standin_raw)

    together_raw = data.get("matches_together")
    if together_raw is None:
        together_raw = data.get("maps_together")
    matches_together = _parse_int_opt(together_raw, min_val=0, max_val=10000)

    url_raw = data.get("source_url")
    if url_raw is None:
        url_raw = data.get("url", "")
    source_url = str(url_raw).strip() if url_raw is not None else ""
    if source_url and not re.match(r"^https?://", source_url, re.I):
        source_url = ""

    return {
        "rank": rank,
        "avg_rating": avg_rating,
        "recent_form": recent_form,
        "maps": maps_out,
        "standin_info": standin_info,
        "matches_together": matches_together,
        "source_url": source_url,
    }


def _extract_source_url(text: str) -> str:
    urls = re.findall(r"https?://[^\s<>\"')\]]+", text)
    if not urls:
        return ""
    for preferred in ("hltv.org", "bo3.gg", "liquipedia.net"):
        for u in urls:
            if preferred in u.lower():
                return u.rstrip(".,;")
    return urls[0].rstrip(".,;")


def _extract_rank(text: str) -> Optional[int]:
    # 1. Приоритет: явный HLTV / World ranking
    primary_patterns = [
        r"(?i)\b(?:world\s+ranking|hltv\s+rank(?:ing)?|мировой\s+рейтинг)\b[^\d#\n]{0,16}\n?\s*#?\s*(\d{1,4})\b",
        r"(?i)\b(?:rank(?:ing)?|ранк|позиция|топ|top)\b\s*[:=\-#]?\s*#?\s*(\d{1,4})\b",
        r"(?i)\b(?:valve\s+ranking|vrs(?:\s+rank(?:ing)?)?)\b[^\d#\n]{0,16}\n?\s*#?\s*(\d{1,4})\b",
    ]
    for pat in primary_patterns:
        m = re.search(pat, text)
        if m:
            val = int(m.group(1))
            if 1 <= val <= 5000:
                return val

    # 2. Фоллбек: отдельная строка вида "#45"
    for line in text.splitlines():
        s = line.strip()
        m = re.fullmatch(r"#\s*(\d{1,4})", s)
        if m:
            val = int(m.group(1))
            if 1 <= val <= 5000:
                return val
    return None


def _extract_avg_rating(text: str) -> Optional[float]:
    # 1. Явная метка Rating / Rating 2.0 / Rating 2.1 / рейтинг (игнорируем версию "2.0"/"2.1")
    explicit = re.search(
        r"(?i)(?:avg\.?\s*|average\s*|team\s*|средний\s*)?"
        r"(?:hltv\s*)?(?:rating|рейтинг)(?:\s*2\.[01])?\s*[:=\-]?\s*\n?\s*([012][.,]\d{2,3})\b",
        text,
    )
    if explicit:
        val = _parse_float_opt(explicit.group(1), 0.40, 2.20)
        if val is not None:
            return round(val, 3)

    # 2. Фоллбек: таблица игроков с колонкой Rating — усредняем 3..7 рейтингов игроков
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for idx, line in enumerate(lines):
        if re.search(r"(?i)\b(?:rating(?:\s*2\.[01])?|рейтинг)\b", line):
            ratings: list[float] = []
            for sub in lines[idx + 1: idx + 12]:
                # Последнее дробное число вида 0.xx / 1.xx в строке игрока
                nums = re.findall(r"\b([01][.,]\d{2})\b", sub)
                if nums:
                    val = _parse_float_opt(nums[-1], 0.50, 1.90)
                    if val is not None:
                        ratings.append(val)
                elif ratings:
                    break
            if 3 <= len(ratings) <= 7:
                return round(sum(ratings) / len(ratings), 3)
    return None


def _extract_recent_form(text: str) -> list[str]:
    # 1. Явно подписанная форма: "form WWLWW", "Recent form: W-L-W-W-L", "форма ВВППВ"
    labeled = re.search(
        r"(?i)(?:recent\s+form|recent\s+matches|last\s+\d+\s*(?:matches)?|form|форма|серия)\s*[:=\-]?\s*\n?\s*([^\n,;]+)",
        text,
    )
    if labeled:
        candidate = labeled.group(1).strip()
        # Берём префикс из W/L/В/П токенов (останавливаемся на первом постороннем слове)
        tokens: list[str] = []
        for part in re.split(r"[\s\-–/|]+", candidate):
            up = part.upper().strip("()[].,")
            if not up:
                continue
            if up in ("W", "WIN", "В"):
                tokens.append("W")
            elif up in ("L", "LOSS", "LOSE", "П"):
                tokens.append("L")
            elif len(up) >= 2 and re.fullmatch(r"[WLВП]{2,15}", up):
                for ch in up:
                    tokens.append("W" if ch in ("W", "В") else "L")
            else:
                break
        if len(tokens) >= 2:
            return tokens[:20]

    # 2. Отдельная строка, состоящая целиком из W/L токенов (например "W W L W L" или "WWLWW")
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if re.fullmatch(r"(?:[WLwl]\s*[\-–/,|]?\s*){3,15}", s) or re.fullmatch(
            r"(?:[ВвПп]\s*[\-–/,|]?\s*){3,15}", s
        ):
            parsed = _normalize_form(s)
            if len(parsed) >= 3:
                return parsed
    return []


def _parse_map_clause(clause: str) -> Optional[dict[str, Any]]:
    """Извлекает ``{played, winrate}`` из фрагмента текста, идущего сразу после названия карты."""
    # Вариант A: явный процент, например "67% (12)", "66.7%\n12 maps", "(12) 67%", "12  66.7%"
    pct_match = re.search(r"(\d{1,3}(?:[.,]\d{1,2})?)\s*%", clause)
    if pct_match:
        wr = _normalize_winrate(pct_match.group(1), is_percent=True)
        if wr is None:
            return None
        # Удаляем сам процент, чтобы случайно не взять его за количество карт
        rest = clause[:pct_match.start()] + " " + clause[pct_match.end():]
        played = 0
        # 1) В скобках: "(12)" или "(12 maps)" или "(8-4)"
        m_wl_paren = re.search(r"\(\s*(\d{1,3})\s*[-/]\s*(\d{1,3})\s*\)", rest)
        if m_wl_paren:
            played = int(m_wl_paren.group(1)) + int(m_wl_paren.group(2))
        else:
            m_paren = re.search(r"\(\s*(\d{1,4})(?:\s*(?:maps?|played|карт\w*|матч\w*))?\s*\)", rest, re.I)
            if m_paren:
                played = int(m_paren.group(1))
            else:
                m_maps = re.search(r"\b(\d{1,4})\s*(?:maps?|played|matches|карт\w*|матч\w*)\b", rest, re.I)
                if m_maps:
                    played = int(m_maps.group(1))
                else:
                    # Табличный вид: "Mirage  12  66.7%" или "Mirage 67% - 12"
                    m_num = re.search(r"(?:^|[\s\-–:|])(\d{1,3})(?:$|[\s,;)|])", rest)
                    if m_num:
                        played = int(m_num.group(1))
        return {"played": played, "winrate": wr}

    # Вариант B: запись побед/поражений без процента, например "8W 4L" или "8W-4L"
    wl_match = re.search(r"(?i)\b(\d{1,3})\s*W\s*[-/\s]\s*(\d{1,3})\s*L\b", clause)
    if wl_match:
        w = int(wl_match.group(1))
        l = int(wl_match.group(2))
        total = w + l
        if total > 0:
            return {"played": total, "winrate": round(w / total, 4)}

    return None


def _extract_maps(text: str) -> dict[str, dict[str, Any]]:
    matches = list(_MAP_PATTERN.finditer(text))
    if not matches:
        return {}

    maps: dict[str, dict[str, Any]] = {}
    for idx, m in enumerate(matches):
        map_key = normalize_map_name(m.group(1))
        if not map_key:
            continue

        start = m.end()
        next_start = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        window_end = min(next_start, start + 90)
        window = text[start:window_end]

        # Ограничиваем окно до 2 переносов строк (хватает для HLTV "Mirage\n66.7%\n12 maps")
        lines = window.splitlines()
        if len(lines) > 3:
            window = "\n".join(lines[:3])

        # Если на первой же строке есть запятая/точка с запятой/pipe после процента — режем по ней
        first_line = lines[0] if lines else ""
        if "%" in first_line:
            clause = re.split(r"[,;|]", first_line, maxsplit=1)[0]
        else:
            clause = window

        parsed = _parse_map_clause(clause)
        if parsed is not None:
            # Если карта уже встречалась, оставляем вариант с большим числом сыгранных карт
            prev = maps.get(map_key)
            if prev is None or parsed["played"] >= prev["played"]:
                maps[map_key] = parsed

    return maps


def _extract_standin_info(text: str) -> str:
    # 1. Явное указание отсутствия замен
    if re.search(
        r"(?i)(?:no\s+stand[- ]?ins?|stand[- ]?in(?:_info)?\s*[:=\-]?\s*(?:none|no|нет)\b"
        r"|без\s+(?:замен|стендин\w*)|full\s+(?:roster|lineup)|полный\s+состав)",
        text,
    ):
        return "none"

    # 2. Упоминание стендина/замены с анализом роли рядом
    for m in re.finditer(r"(?i)\b(?:stand[- ]?in(?:_info)?|sub(?:stitute)?|стендин\w*|замен\w*)\b", text):
        lo = max(0, m.start() - 35)
        hi = min(len(text), m.end() + 45)
        snippet = text[lo:hi].lower()
        # Отсекаем отрицание прямо перед словом
        if re.search(r"\b(?:no|without|без|нет)\s+$", text[lo:m.start()].lower()):
            continue
        if any(k in snippet for k in ("igl", "awp", "awper", "sniper", "captain", "капитан", "снайпер", "авп")):
            return "igl_or_awp"
        if any(k in snippet for k in ("rifle", "rifler", "entry", "lurk", "support", "рифлер")):
            return "rifle"
        return "unknown"

    return "none"


def _extract_matches_together(text: str) -> Optional[int]:
    patterns = [
        r"(?i)\b(?:matches|maps|games|матчей|карт)?\s*(?:played\s+)?(?:together|вместе)\s*[:=\-]?\s*(\d{1,4})\b",
        r"(?i)\b(\d{1,4})\s*(?:official\s+)?(?:matches|maps|games|матчей|карт)\s*(?:together|вместе|as\s+(?:a\s+)?(?:5|five|core|lineup))\b",
        r"(?i)\bmatches_together\s*[:=\-]\s*(\d{1,4})\b",
        r"(?i)\bmaps\s+played\s*[:=\-]?\s*\n?\s*(\d{1,4})\b",
    ]
    for pat in patterns:
        m = re.search(pat, text)
        if m:
            val = int(m.group(1))
            if 0 <= val <= 10000:
                return val
    return None


def parse_hltv_text(raw_text: str) -> dict[str, Any]:
    """Парсит скопированный текст со страницы HLTV или короткую заметку в словарь ``HltvTeamStats``.

    Примеры поддерживаемого ввода:
    - Короткая строка: ``rank #45, rating 1.09, form WWLWW, mirage 67% (12), ancient 58% (10)``
    - Копипаст со страницы команды/статистики HLTV (многострочный блок World ranking, Rating 2.1, Maps).
    """
    if not isinstance(raw_text, str) or not raw_text.strip():
        return HltvTeamStats().to_dict()

    text = raw_text.replace("\r\n", "\n").replace("\r", "\n")

    extracted = {
        "rank": _extract_rank(text),
        "avg_rating": _extract_avg_rating(text),
        "recent_form": _extract_recent_form(text),
        "maps": _extract_maps(text),
        "standin_info": _extract_standin_info(text),
        "matches_together": _extract_matches_together(text),
        "source_url": _extract_source_url(text),
    }
    return normalize_hltv_dict(extracted)


def build_research_links(team_name: str) -> dict[str, str]:
    """Строит прямые ссылки для быстрой ручной проверки команды на HLTV, Bo3.gg и Liquipedia."""
    clean = " ".join(str(team_name or "").split())
    q = urllib.parse.quote_plus(clean)
    return {
        "team": clean,
        "hltv": f"https://www.hltv.org/search?query={q}",
        "bo3": f"https://bo3.gg/search?q={q}",
        "liquipedia": f"https://liquipedia.net/counterstrike/index.php?search={q}",
    }


# ---------------------------------------------------------------- Бонус: открытый рейтинг Valve (VRS)
def _norm_team_key(name: str) -> str:
    return re.sub(r"[^a-z0-9а-яё]+", "", (name or "").lower())


def _clean_md_cell(cell: str) -> str:
    # Убираем markdown-ссылки [Text](url) и жирный/курсив
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cell)
    s = s.replace("**", "").replace("__", "").replace("`", "")
    return s.strip()


def parse_vrs_markdown(md_text: str) -> dict[str, dict[str, Any]]:
    """Разбирает markdown-таблицу Valve Regional Standings (VRS) из репозитория ValveSoftware."""
    if not isinstance(md_text, str) or not md_text.strip():
        return {}

    standings: dict[str, dict[str, Any]] = {}
    for line in md_text.splitlines():
        s = line.strip()
        if not s.startswith("|") or "|" not in s[1:]:
            continue
        cells = [_clean_md_cell(c) for c in s.strip("|").split("|")]
        if len(cells) < 3:
            continue
        # Пропускаем заголовок и разделитель |---|---|
        if not re.fullmatch(r"\d+", cells[0]):
            continue
        rank = int(cells[0])
        points = _parse_int_opt(cells[1], min_val=0, max_val=100000) or 0
        team_name = cells[2].strip()
        if not team_name:
            continue
        roster: list[str] = []
        if len(cells) >= 4 and cells[3]:
            roster = [p.strip() for p in cells[3].split(",") if p.strip()]
        key = _norm_team_key(team_name)
        if key:
            standings[key] = {
                "rank": rank,
                "points": points,
                "team": team_name,
                "roster": roster,
            }
    return standings


def fetch_vrs_standings(
    cache: Any = None,
    *,
    region: str = "global",
    timeout: int = 15,
    http_get_fn: Optional[Callable[..., tuple[int, str]]] = None,
) -> dict[str, dict[str, Any]]:
    """Безопасно загружает свежий открытый рейтинг Valve (VRS) с официального GitHub.

    Кэшируется на 24 часа. При отсутствии сети или любой ошибке тихо возвращает ``{}``.
    """
    reg = re.sub(r"[^a-z]+", "", (region or "global").lower()) or "global"
    cache_key = f"vrs:standings:{reg}"
    if cache is not None:
        cached = cache.get(cache_key)
        if isinstance(cached, dict) and cached:
            return cached

    getter = http_get_fn or _default_http_get
    gh_headers = {"Accept": "application/vnd.github+json"}

    download_url: Optional[str] = None
    try:
        # 1. Находим последний год в live/
        code, body = getter(_VRS_API_ROOT, headers=gh_headers, timeout=timeout)
        if code == 200 and body:
            entries = json.loads(body)
            if isinstance(entries, list):
                years = sorted(
                    (e["name"] for e in entries if isinstance(e, dict) and e.get("type") == "dir" and re.fullmatch(r"\d{4}", str(e.get("name", "")))),
                    reverse=True,
                )
                for yr in years[:2]:
                    y_code, y_body = getter(f"{_VRS_API_ROOT}/{yr}", headers=gh_headers, timeout=timeout)
                    if y_code != 200 or not y_body:
                        continue
                    files = json.loads(y_body)
                    if not isinstance(files, list):
                        continue
                    prefix = f"standings_{reg}"
                    candidates = sorted(
                        (
                            f for f in files
                            if isinstance(f, dict)
                            and str(f.get("name", "")).lower().startswith(prefix)
                            and str(f.get("name", "")).lower().endswith(".md")
                            and f.get("download_url")
                        ),
                        key=lambda f: str(f.get("name", "")),
                        reverse=True,
                    )
                    if candidates:
                        download_url = str(candidates[0]["download_url"])
                        break
    except Exception:
        download_url = None

    # 2. Фоллбек на прямой raw-путь, если GitHub API не ответил / исчерпан лимит
    urls_to_try = []
    if download_url:
        urls_to_try.append(download_url)
    cur_year = datetime.date.today().year
    urls_to_try.append(f"{_VRS_RAW_FALLBACK}/live/{cur_year}/standings_{reg}.md")
    urls_to_try.append(f"{_VRS_RAW_FALLBACK}/standings_{reg}.md")

    for url in urls_to_try:
        try:
            code, md_body = getter(url, headers={"Accept": "text/plain"}, timeout=timeout)
        except Exception:
            continue
        if code == 200 and md_body:
            parsed = parse_vrs_markdown(md_body)
            if parsed:
                if cache is not None:
                    cache.set(cache_key, parsed, ttl_sec=TTL_VRS)
                return parsed

    return {}


def lookup_vrs_rank(
    team_name: str,
    standings: dict[str, dict[str, Any]],
) -> Optional[dict[str, Any]]:
    """Ищет команду в загруженной таблице VRS (сначала точное совпадение, затем мягкое)."""
    key = _norm_team_key(team_name)
    if not key or not standings:
        return None
    if key in standings:
        return standings[key]
    if len(key) >= 4:
        for k, entry in standings.items():
            if len(k) >= 4 and (key in k or k in key):
                return entry
    return None
