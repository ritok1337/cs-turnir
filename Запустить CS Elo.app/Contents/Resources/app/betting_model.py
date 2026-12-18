"""Математическая модель оценки тир-2/3 CS2 матчей и фильтр Скептика.

Учитывает FACEIT Elo (с эффективным расчётом слабого звена и бонусом звезды),
статистику HLTV (Rating 2.0/2.1, ранг HLTV/VRS, свежую форму, командный маппул),
контекстные факторы (стендины, сыгранность, пинг, мотивация, усталость),
сравнение с несколькими БК, проверку линии Pinnacle и управление банком.

Только стандартная библиотека Python 3.9+.
"""
from __future__ import annotations

import math
import re
from typing import Any

# Константы модели
ELO_DIVISOR = 500.0
MAP_PROB_CAP = 0.83
WEAK_LINK_THRESHOLD = 250.0
WEAK_LINK_FACTOR = 0.25
STAR_MIN_ELO = 3200.0
STAR_ADVANTAGE_THRESHOLD = 300.0
STAR_BONUS_BO1 = 30.0
STAR_BONUS_BO3 = 15.0

# Калибровка FACEIT Elo и региональных платформ (5EWin / Perfect World)
FACEIT_ELO_SOFT_CAP = 290.0            # мягкое насыщение (tanh) для больших разрывов FACEIT Elo
FACEIT_LOW_RELIABILITY_WEIGHT = 0.20   # вес FACEIT Elo при low_faceit_reliability=True (>=3 игроков)
FACEIT_LOW_RELIABILITY_MIN_VALID = 3   # при <3 найденных игроках на FACEIT вес = 0%
FACEIT_MAP_BASELINE = 0.57             # базовый винрейт на FACEIT-пагах (выше 0.50 из-за подъёма рейтинга)

# Веса и потолки HLTV
HLTV_RATING_SCALE = 800.0      # +0.10 рейтинга -> +80 Elo
HLTV_RATING_CAP = 160.0
HLTV_RANK_SCALE = 200.0        # логарифмическая шкала ранга (откалибрована против FACEIT Elo)
HLTV_RANK_OFFSET = 5.0
HLTV_RANK_CAP = 220.0
UNRANKED_HLTV_RANK = 200       # эффективный ранг unranked-команды против команды с рангом HLTV
HLTV_TIER_DAMP_START = 40.0    # порог |rank_elo|, после которого снижается вес FACEIT-пагов
HLTV_TIER_DAMP_SPAN = 140.0    # диапазон плавного снижения веса FACEIT Elo
HLTV_TIER_MIN_WEIGHT_UNRANKED = 0.25   # мин. вес FACEIT Elo в паре ranked vs unranked
HLTV_TIER_MIN_WEIGHT_RANKED = 0.45     # мин. вес FACEIT Elo при большом разрыве двух ranked-команд
HLTV_FORM_SCALE = 140.0
HLTV_FORM_STREAK_BONUS = 10.0
HLTV_FORM_CAP = 90.0
HLTV_MAP_MIN_PLAYED = 4
HLTV_MAP_SCALE = 300.0
HLTV_MAP_CAP = 120.0
HLTV_POOL_SCALE = 260.0
HLTV_POOL_CAP = 100.0

# Контекстные поправки (в эквиваленте Elo)
STANDIN_PENALTIES = {
    "none": 0.0,
    "rifle": -60.0,
    "igl_or_awp": -120.0,
    "unknown": 0.0,  # обрабатывается как красный флаг Скептика
}
NEW_MIX_THRESHOLD = 10
NEW_MIX_PENALTY = -70.0
PING_ADJUSTMENT = 75.0
LOW_MOTIVATION_PENALTY = -60.0
FATIGUE_PENALTY = -50.0

# Пороги Скептика и банкролла
PINNACLE_DROP_AGAINST_PCT = 15.0
PINNACLE_DROP_ANY_PCT = 20.0
MIN_ODDS = 1.30
MAX_ODDS = 3.50
MIN_EV_BO3_PCT = 5.0
MIN_EV_BO1_PCT = 8.0
EV_ANOMALY_YELLOW_PCT = 22.0
EV_ANOMALY_RED_PCT = 35.0
BO1_CLOSE_DELTA_THRESHOLD = 250.0
STALE_WARN_DAYS = 60
STALE_RED_DAYS = 90
KELLY_FRACTION = 0.25
KELLY_MAX_STAKE_PCT = 3.0

VERDICT_RU = {
    "BET": "СТАВКА",
    "HALF_BET": "0.5 СТАВКИ",
    "WAIT_VETO": "ЖДАТЬ ВЕТО",
    "SKIP": "ПРОПУСК",
}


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


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _norm_map_name(name: Any) -> str:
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


def _norm_winrate(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        cleaned = value.strip().rstrip("%").strip().replace(",", ".")
        if not cleaned:
            return None
        value = cleaned
    try:
        wr = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(wr) or math.isinf(wr):
        return None
    if wr > 1.0:
        wr = wr / 100.0
    return _clamp(wr, 0.0, 1.0)


def _safe_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(num) or math.isinf(num):
        return None
    return num


def _safe_int(value: Any) -> int | None:
    num = _safe_float(value)
    if num is None:
        return None
    return int(round(num))


def _extract_played(stats: dict[str, Any], prefer: str = "played") -> int:
    first = prefer
    second = "matches" if prefer == "played" else "played"
    raw = stats.get(first)
    if raw is None:
        raw = stats.get(second)
    return _safe_int(raw) or 0


def compute_team_elo_base(players: list[dict[str, Any]]) -> dict[str, Any]:
    """Считает базовые FACEIT-метрики команды по активным (не bench) игрокам."""
    active = [p for p in (players or []) if isinstance(p, dict) and not p.get("bench", False)]
    valid_elos: list[float] = []
    missing_players: list[str] = []
    stale_60_players: list[str] = []
    stale_90_players: list[str] = []
    unreliable_count = 0

    for idx, p in enumerate(active):
        nick = str(p.get("nick") or p.get("name") or p.get("faceit_nick") or f"player_{idx + 1}")
        elo = _safe_float(p.get("elo"))
        verified = p.get("verified", True)
        raw_stale = p.get("stale_days")
        if raw_stale is None and isinstance(p.get("activity"), dict):
            raw_stale = p["activity"].get("stale_days")
        stale_days = _safe_float(raw_stale)

        is_valid = elo is not None and elo > 0 and (verified is not False)
        is_stale_90 = stale_days is not None and stale_days > STALE_RED_DAYS
        is_stale_60 = stale_days is not None and stale_days > STALE_WARN_DAYS

        if is_valid:
            valid_elos.append(elo)
        else:
            missing_players.append(nick)

        if is_stale_90:
            stale_90_players.append(nick)
        elif is_stale_60:
            stale_60_players.append(nick)

        if (not is_valid) or is_stale_90:
            unreliable_count += 1

    # Если передано меньше 5 активных игроков, недостающих считаем отсутствующими
    shortfall = max(0, 5 - len(active))
    missing_count = len(missing_players) + shortfall
    unreliable_count += shortfall

    if not valid_elos:
        return {
            "active_count": len(active),
            "valid_count": 0,
            "missing_count": missing_count,
            "missing_players": missing_players,
            "stale_60_count": len(stale_60_players),
            "stale_90_count": len(stale_90_players),
            "stale_60_players": stale_60_players,
            "stale_90_players": stale_90_players,
            "unreliable_count": unreliable_count,
            "elo_avg": None,
            "elo_min": None,
            "elo_max": None,
            "weak_link_penalty": 0.0,
            "star_bonus": 0.0,
            "elo_eff": None,
        }

    elo_avg = sum(valid_elos) / len(valid_elos)
    elo_min = min(valid_elos)
    elo_max = max(valid_elos)
    weak_link_penalty = WEAK_LINK_FACTOR * max(0.0, elo_avg - elo_min - WEAK_LINK_THRESHOLD)

    return {
        "active_count": len(active),
        "valid_count": len(valid_elos),
        "missing_count": missing_count,
        "missing_players": missing_players,
        "stale_60_count": len(stale_60_players),
        "stale_90_count": len(stale_90_players),
        "stale_60_players": stale_60_players,
        "stale_90_players": stale_90_players,
        "unreliable_count": unreliable_count,
        "elo_avg": round(elo_avg, 2),
        "elo_min": round(elo_min, 2),
        "elo_max": round(elo_max, 2),
        "weak_link_penalty": round(weak_link_penalty, 2),
        "star_bonus": 0.0,
        "elo_eff": round(elo_avg - weak_link_penalty, 2),
    }


def compute_effective_elo_pair(
    players_a: list[dict[str, Any]],
    players_b: list[dict[str, Any]],
    match_format: str = "BO3",
) -> tuple[dict[str, Any], dict[str, Any], float]:
    """Считает эффективное Elo для обеих команд с учётом бонуса звезды против соперника."""
    fmt = str(match_format or "BO3").strip().upper()
    star_bonus_val = STAR_BONUS_BO1 if fmt == "BO1" else STAR_BONUS_BO3

    info_a = compute_team_elo_base(players_a)
    info_b = compute_team_elo_base(players_b)

    if info_a["elo_max"] is not None and info_b["elo_avg"] is not None:
        if info_a["elo_max"] >= STAR_MIN_ELO and (info_a["elo_max"] - info_b["elo_avg"]) >= STAR_ADVANTAGE_THRESHOLD:
            info_a["star_bonus"] = star_bonus_val
            info_a["elo_eff"] = round(info_a["elo_avg"] - info_a["weak_link_penalty"] + star_bonus_val, 2)

    if info_b["elo_max"] is not None and info_a["elo_avg"] is not None:
        if info_b["elo_max"] >= STAR_MIN_ELO and (info_b["elo_max"] - info_a["elo_avg"]) >= STAR_ADVANTAGE_THRESHOLD:
            info_b["star_bonus"] = star_bonus_val
            info_b["elo_eff"] = round(info_b["elo_avg"] - info_b["weak_link_penalty"] + star_bonus_val, 2)

    if info_a["elo_eff"] is not None and info_b["elo_eff"] is not None:
        delta_base = round(info_a["elo_eff"] - info_b["elo_eff"], 2)
    else:
        delta_base = 0.0

    return info_a, info_b, delta_base


def _normalize_form(raw_form: Any) -> list[str]:
    if not raw_form:
        return []
    if isinstance(raw_form, str):
        items = list(raw_form.strip().upper())
    elif isinstance(raw_form, (list, tuple)):
        items = [str(x).strip().upper() for x in raw_form]
    else:
        return []
    return [x for x in items if x in ("W", "L")]


def _has_hltv_data(hltv: dict[str, Any] | None) -> bool:
    if not isinstance(hltv, dict) or not hltv:
        return False
    if _safe_int(hltv.get("rank")) is not None:
        return True
    if _safe_float(hltv.get("avg_rating")) is not None:
        return True
    if _normalize_form(hltv.get("recent_form")):
        return True
    maps = hltv.get("maps")
    if isinstance(maps, dict) and any(
        _extract_played(v, prefer="played") > 0 and _norm_winrate(v.get("winrate")) is not None
        for v in maps.values()
        if isinstance(v, dict)
    ):
        return True
    return False


def _score_form(form: list[str]) -> float:
    """Переводит серию W/L (до 10 последних матчей) в баллы Elo (центр = 0)."""
    if not form:
        return 0.0
    recent = form[-10:]
    n = len(recent)
    wins = sum(1 for r in recent if r == "W")
    eff_wr = (wins + 1.5) / (n + 3.0)
    score = (eff_wr - 0.5) * HLTV_FORM_SCALE

    # Дополнительный импульс за серию 4+ побед или поражений подряд в конце
    tail = recent[-1]
    streak = 0
    for r in reversed(recent):
        if r == tail:
            streak += 1
        else:
            break
    if streak >= 4:
        score += HLTV_FORM_STREAK_BONUS if tail == "W" else -HLTV_FORM_STREAK_BONUS

    return score


def _aggregate_faceit_maps(players: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Агрегирует статистику карт FACEIT по активным подтверждённым игрокам команды."""
    buckets: dict[str, list[tuple[int, float]]] = {}
    for p in (players or []):
        if not isinstance(p, dict):
            continue
        if p.get("bench", False) or p.get("verified", True) is False:
            continue
        fmaps = p.get("faceit_maps")
        if not isinstance(fmaps, dict) or not fmaps:
            cs2_stats = p.get("cs2_stats")
            fmaps = cs2_stats.get("maps") if isinstance(cs2_stats, dict) else None
        if not isinstance(fmaps, dict):
            continue
        for raw_map, stats in fmaps.items():
            if not isinstance(stats, dict):
                continue
            m = _norm_map_name(raw_map)
            if not m:
                continue
            played = _extract_played(stats, prefer="matches")
            wr = _norm_winrate(stats.get("winrate"))
            if played > 0 and wr is not None:
                buckets.setdefault(m, []).append((played, wr))

    result: dict[str, dict[str, Any]] = {}
    for m, items in buckets.items():
        total_matches = sum(c for c, _ in items)
        if total_matches <= 0:
            continue
        weighted_wr = sum(c * w for c, w in items) / total_matches
        avg_matches = max(1, round(total_matches / len(items)))
        result[m] = {
            "played": avg_matches,
            "winrate": round(weighted_wr, 4),
            "source": "faceit",
        }
    return result


def _is_low_faceit_reliability(team: dict[str, Any] | None) -> bool:
    if not isinstance(team, dict):
        return False
    ctx = team.get("context") if isinstance(team.get("context"), dict) else {}
    return bool(ctx.get("low_faceit_reliability", False))


def _extract_team_maps(team: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Объединяет маппул команды: приоритет HLTV (при played >= 4), фоллбек/дополнение FACEIT.

    Если для команды указан флаг low_faceit_reliability (Китай / Корея — 5EWin / PW),
    статистика faceit_maps не используется.
    """
    use_faceit_maps = not _is_low_faceit_reliability(team)
    faceit_maps = _aggregate_faceit_maps(team.get("players") or []) if use_faceit_maps else {}
    hltv = team.get("hltv") or {}
    raw_hltv_maps = hltv.get("maps") if isinstance(hltv, dict) else None

    combined: dict[str, dict[str, Any]] = dict(faceit_maps)
    if isinstance(raw_hltv_maps, dict):
        for raw_map, stats in raw_hltv_maps.items():
            if not isinstance(stats, dict):
                continue
            m = _norm_map_name(raw_map)
            if not m:
                continue
            played = _extract_played(stats, prefer="played")
            wr = _norm_winrate(stats.get("winrate"))
            if played <= 0 or wr is None:
                continue

            if played >= HLTV_MAP_MIN_PLAYED:
                combined[m] = {
                    "played": played,
                    "winrate": round(wr, 4),
                    "source": "hltv",
                }
            elif m in faceit_maps:
                # Небольшая выборка HLTV дополняется FACEIT
                f_entry = faceit_maps[m]
                f_weight = min(float(f_entry["played"]), 12.0) * 0.4
                h_weight = float(played)
                blended_wr = (wr * h_weight + f_entry["winrate"] * f_weight) / (h_weight + f_weight)
                combined[m] = {
                    "played": played + min(f_entry["played"], 6),
                    "winrate": round(blended_wr, 4),
                    "source": "blended",
                }
            else:
                combined[m] = {
                    "played": played,
                    "winrate": round(wr, 4),
                    "source": "hltv_low_sample",
                }
    return combined


def _team_single_map_strength(entry: dict[str, Any] | None) -> float:
    """Возвращает сглаженное отклонение винрейта команды от базового уровня на одной карте."""
    if not entry:
        return 0.0
    played = entry["played"]
    wr = entry["winrate"]
    source = entry["source"]

    if source == "hltv":
        prior = 4.0
        weight = 1.0
        baseline = 0.50
    elif source == "blended":
        prior = 5.0
        weight = 0.75
        baseline = 0.50
    elif source == "hltv_low_sample":
        prior = 5.0
        weight = 0.7
        baseline = 0.50
    else:  # faceit
        prior = 10.0
        weight = 0.45
        baseline = FACEIT_MAP_BASELINE

    wr_shrunk = (wr * played + baseline * prior) / (played + prior)
    return (wr_shrunk - baseline) * weight


def _team_overall_pool_strength(maps_dict: dict[str, dict[str, Any]]) -> float:
    """Оценивает общее качество маппула команды, если конкретные карты матча неизвестны."""
    if not maps_dict:
        return 0.0
    # Если есть достаточно HLTV-карт (played >= 4), опираемся на них
    hltv_solid = {m: v for m, v in maps_dict.items() if v["source"] == "hltv"}
    selected = hltv_solid if len(hltv_solid) >= 2 else maps_dict

    weighted_sum = 0.0
    total_w = 0.0
    strong_maps = 0
    for entry in selected.values():
        strength = _team_single_map_strength(entry)
        sample_w = float(min(entry["played"], 15))
        weighted_sum += strength * sample_w
        total_w += sample_w
        if entry["source"] == "hltv" and entry["winrate"] >= 0.55 and entry["played"] >= HLTV_MAP_MIN_PLAYED:
            strong_maps += 1

    if total_w <= 0:
        return 0.0
    avg_strength = weighted_sum / total_w
    breadth_bonus = 0.025 * max(0, strong_maps - 3)
    return avg_strength + breadth_bonus


def compute_hltv_adjustments(
    team_a: dict[str, Any],
    team_b: dict[str, Any],
    expected_maps: list[str] | None = None,
) -> dict[str, Any]:
    """Вычисляет все поправки на основе HLTV (и фоллбека маппула FACEIT) в баллах Elo."""
    hltv_a = team_a.get("hltv") if isinstance(team_a.get("hltv"), dict) else {}
    hltv_b = team_b.get("hltv") if isinstance(team_b.get("hltv"), dict) else {}

    # 1. Разница HLTV Rating 2.0/2.1
    rating_a = _safe_float(hltv_a.get("avg_rating"))
    rating_b = _safe_float(hltv_b.get("avg_rating"))
    if rating_a is not None and rating_b is not None:
        rating_elo = round(_clamp((rating_a - rating_b) * HLTV_RATING_SCALE, -HLTV_RATING_CAP, HLTV_RATING_CAP), 2)
    else:
        rating_elo = 0.0

    # 2. Разница позиции в рейтинге HLTV / VRS (логарифмическая шкала)
    rank_a = _safe_int(hltv_a.get("rank"))
    rank_b = _safe_int(hltv_b.get("rank"))
    if rank_a is not None and rank_a <= 0:
        rank_a = None
    if rank_b is not None and rank_b <= 0:
        rank_b = None

    hltv_disabled_a = bool(hltv_a.get("disabled")) or bool(hltv_a.get("ignore_rank"))
    hltv_disabled_b = bool(hltv_b.get("disabled")) or bool(hltv_b.get("ignore_rank"))

    eff_rank_a = rank_a
    eff_rank_b = rank_b
    unranked_inferred_a = False
    unranked_inferred_b = False

    if rank_a is not None and rank_b is None and not hltv_disabled_b:
        eff_rank_b = max(UNRANKED_HLTV_RANK, rank_a)
        unranked_inferred_b = True
    elif rank_b is not None and rank_a is None and not hltv_disabled_a:
        eff_rank_a = max(UNRANKED_HLTV_RANK, rank_b)
        unranked_inferred_a = True

    if eff_rank_a is not None and eff_rank_b is not None:
        rank_elo = round(
            _clamp(
                HLTV_RANK_SCALE * math.log10((eff_rank_b + HLTV_RANK_OFFSET) / (eff_rank_a + HLTV_RANK_OFFSET)),
                -HLTV_RANK_CAP,
                HLTV_RANK_CAP,
            ),
            2,
        )
    else:
        rank_elo = 0.0

    # 3. Свежая форма последних матчей HLTV
    form_a = _normalize_form(hltv_a.get("recent_form"))
    form_b = _normalize_form(hltv_b.get("recent_form"))
    if form_a or form_b:
        form_elo = round(_clamp(_score_form(form_a) - _score_form(form_b), -HLTV_FORM_CAP, HLTV_FORM_CAP), 2)
    else:
        form_elo = 0.0

    # 4. Маппул (HLTV приоритет при played >= 4, фоллбек FACEIT)
    maps_a = _extract_team_maps(team_a)
    maps_b = _extract_team_maps(team_b)
    norm_expected = [_norm_map_name(m) for m in (expected_maps or []) if _norm_map_name(m)]

    per_map_elo: dict[str, float] = {}
    if norm_expected:
        for m in norm_expected:
            sa = _team_single_map_strength(maps_a.get(m))
            sb = _team_single_map_strength(maps_b.get(m))
            per_map_elo[m] = round(_clamp((sa - sb) * HLTV_MAP_SCALE, -HLTV_MAP_CAP, HLTV_MAP_CAP), 2)
        mappool_elo = round(sum(per_map_elo.values()) / len(per_map_elo), 2)
        mappool_mode = "expected_maps"
    else:
        pool_a = _team_overall_pool_strength(maps_a)
        pool_b = _team_overall_pool_strength(maps_b)
        mappool_elo = round(_clamp((pool_a - pool_b) * HLTV_POOL_SCALE, -HLTV_POOL_CAP, HLTV_POOL_CAP), 2)
        mappool_mode = "overall_pool"

    total = round(rating_elo + rank_elo + form_elo + mappool_elo, 2)
    return {
        "rating_elo": rating_elo,
        "rank_elo": rank_elo,
        "form_elo": form_elo,
        "mappool_elo": mappool_elo,
        "mappool_mode": mappool_mode,
        "per_map_elo": per_map_elo,
        "total": total,
        "has_hltv_a": _has_hltv_data(hltv_a),
        "has_hltv_b": _has_hltv_data(hltv_b),
        "maps_resolved_a": maps_a,
        "maps_resolved_b": maps_b,
        "form_a": form_a,
        "form_b": form_b,
        "rank_a": rank_a,
        "rank_b": rank_b,
        "effective_rank_a": eff_rank_a,
        "effective_rank_b": eff_rank_b,
        "unranked_inferred_a": unranked_inferred_a,
        "unranked_inferred_b": unranked_inferred_b,
        "rating_a": rating_a,
        "rating_b": rating_b,
    }


def compute_faceit_elo_weight(
    elo_a: dict[str, Any],
    elo_b: dict[str, Any],
    hltv_adj: dict[str, Any],
    low_rel_a: bool = False,
    low_rel_b: bool = False,
) -> tuple[float, str]:
    """Определяет вес разницы FACEIT Elo и причину корректировки."""
    if elo_a["valid_count"] == 0 or elo_b["valid_count"] == 0:
        if low_rel_a or low_rel_b:
            return 0.0, "low_faceit_reliability_lt3"
        return 0.0, "no_faceit_data"

    if (low_rel_a and elo_a["valid_count"] < FACEIT_LOW_RELIABILITY_MIN_VALID) or (
        low_rel_b and elo_b["valid_count"] < FACEIT_LOW_RELIABILITY_MIN_VALID
    ):
        return 0.0, "low_faceit_reliability_lt3"

    if low_rel_a or low_rel_b:
        return FACEIT_LOW_RELIABILITY_WEIGHT, "low_faceit_reliability"

    abs_rank = abs(float(hltv_adj.get("rank_elo") or 0.0))
    unranked_mismatch = bool(hltv_adj.get("unranked_inferred_a") or hltv_adj.get("unranked_inferred_b"))
    if abs_rank > HLTV_TIER_DAMP_START:
        min_w = HLTV_TIER_MIN_WEIGHT_UNRANKED if unranked_mismatch else HLTV_TIER_MIN_WEIGHT_RANKED
        frac = min(1.0, (abs_rank - HLTV_TIER_DAMP_START) / HLTV_TIER_DAMP_SPAN)
        weight = round(1.0 - frac * (1.0 - min_w), 4)
        return weight, "hltv_tier_gap"

    return 1.0, "normal"


def _get_standin_info(team: dict[str, Any]) -> str:
    hltv = team.get("hltv") if isinstance(team.get("hltv"), dict) else {}
    ctx = team.get("context") if isinstance(team.get("context"), dict) else {}

    def _clean(raw: Any) -> str:
        if raw is None or isinstance(raw, bool):
            return ""
        return str(raw).strip().lower()

    # Явное не-"none" значение из context имеет приоритет над дефолтным "none" из hltv_data
    ctx_val = _clean(ctx.get("standin_info"))
    hltv_val = _clean(hltv.get("standin_info"))
    if ctx_val and ctx_val != "none":
        val = ctx_val
    elif hltv_val and hltv_val != "none":
        val = hltv_val
    else:
        val = "none"
    return val if val in STANDIN_PENALTIES else "unknown"


def _get_matches_together(team: dict[str, Any]) -> int | None:
    hltv = team.get("hltv") if isinstance(team.get("hltv"), dict) else {}
    ctx = team.get("context") if isinstance(team.get("context"), dict) else {}
    val = _safe_int(hltv.get("matches_together"))
    if val is None:
        val = _safe_int(ctx.get("matches_together"))
    if val is not None and val < 0:
        return None
    return val


def compute_context_adjustments(team_a: dict[str, Any], team_b: dict[str, Any]) -> dict[str, Any]:
    """Считает контекстные поправки: стендины, новый микс, пинг, мотивация, усталость."""
    ctx_a = team_a.get("context") if isinstance(team_a.get("context"), dict) else {}
    ctx_b = team_b.get("context") if isinstance(team_b.get("context"), dict) else {}

    # Стендины
    standin_a = _get_standin_info(team_a)
    standin_b = _get_standin_info(team_b)
    standin_elo = round(STANDIN_PENALTIES[standin_a] - STANDIN_PENALTIES[standin_b], 2)

    # Новый микс (< 10 официальных матчей вместе против сыгранного)
    mt_a = _get_matches_together(team_a)
    mt_b = _get_matches_together(team_b)
    is_mix_a = mt_a is not None and mt_a < NEW_MIX_THRESHOLD
    is_mix_b = mt_b is not None and mt_b < NEW_MIX_THRESHOLD
    mix_pen_a = NEW_MIX_PENALTY if is_mix_a else 0.0
    mix_pen_b = NEW_MIX_PENALTY if is_mix_b else 0.0
    synergy_elo = round(mix_pen_a - mix_pen_b, 2)

    # Пинг (±75 Elo; корректно обрабатывает как симметричный +1/-1, так и односторонний +1/0)
    ping_a = int(_clamp(_safe_int(ctx_a.get("ping_advantage")) or 0, -1, 1))
    ping_b = int(_clamp(_safe_int(ctx_b.get("ping_advantage")) or 0, -1, 1))
    net_ping = int(_clamp(ping_a - ping_b, -1, 1))
    ping_elo = round(net_ping * PING_ADJUSTMENT, 2)

    # Мотивация (low -> -60)
    mot_a = str(ctx_a.get("motivation") or "normal").strip().lower()
    mot_b = str(ctx_b.get("motivation") or "normal").strip().lower()
    mot_pen_a = LOW_MOTIVATION_PENALTY if mot_a == "low" else 0.0
    mot_pen_b = LOW_MOTIVATION_PENALTY if mot_b == "low" else 0.0
    motivation_elo = round(mot_pen_a - mot_pen_b, 2)

    # Усталость (-50)
    fat_a = bool(ctx_a.get("fatigue", False))
    fat_b = bool(ctx_b.get("fatigue", False))
    fat_pen_a = FATIGUE_PENALTY if fat_a else 0.0
    fat_pen_b = FATIGUE_PENALTY if fat_b else 0.0
    fatigue_elo = round(fat_pen_a - fat_pen_b, 2)

    # Флаг региональной платформы (Китай / Корея — 5EWin / Perfect World)
    low_rel_a = bool(ctx_a.get("low_faceit_reliability", False))
    low_rel_b = bool(ctx_b.get("low_faceit_reliability", False))

    total = round(standin_elo + synergy_elo + ping_elo + motivation_elo + fatigue_elo, 2)
    return {
        "standin_elo": standin_elo,
        "synergy_elo": synergy_elo,
        "ping_elo": ping_elo,
        "motivation_elo": motivation_elo,
        "fatigue_elo": fatigue_elo,
        "total": total,
        "standin_a": standin_a,
        "standin_b": standin_b,
        "matches_together_a": mt_a,
        "matches_together_b": mt_b,
        "net_ping": net_ping,
        "motivation_a": mot_a,
        "motivation_b": mot_b,
        "fatigue_a": fat_a,
        "fatigue_b": fat_b,
        "low_faceit_reliability_a": low_rel_a,
        "low_faceit_reliability_b": low_rel_b,
    }


def map_win_prob(delta_elo: float, cap: float = MAP_PROB_CAP) -> float:
    """Вероятность победы команды A на 1 карте по формуле Elo с делителем 500 и потолком 0.83."""
    raw = 1.0 / (1.0 + 10.0 ** (-delta_elo / ELO_DIVISOR))
    return _clamp(raw, 1.0 - cap, cap)


def compute_match_probabilities(
    delta_non_map: float,
    mappool_elo: float,
    match_format: str = "BO3",
    expected_maps: list[str] | None = None,
    per_map_elo: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Считает вероятности победы A/B и справедливые коэффициенты для BO1 и BO3."""
    fmt = str(match_format or "BO3").strip().upper()
    norm_maps = [_norm_map_name(m) for m in (expected_maps or []) if _norm_map_name(m)]
    delta_total = delta_non_map + mappool_elo

    per_map_probs: dict[str, float] = {}
    if fmt == "BO1":
        p_a = map_win_prob(delta_total)
        if len(norm_maps) == 1:
            per_map_probs[norm_maps[0]] = round(p_a, 4)
        mode = "bo1_map"
    else:
        if len(norm_maps) == 3 and per_map_elo:
            probs = []
            for m in norm_maps:
                pm = map_win_prob(delta_non_map + per_map_elo.get(m, 0.0))
                per_map_probs[m] = round(pm, 4)
                probs.append(pm)
            p1, p2, p3 = probs
            p_a = p1 * p2 + p1 * (1.0 - p2) * p3 + (1.0 - p1) * p2 * p3
            mode = "bo3_three_maps"
        else:
            p_map = map_win_prob(delta_total)
            p_bo3_raw = (p_map ** 2) * (3.0 - 2.0 * p_map)
            p_a = 0.85 * p_bo3_raw + 0.15 * p_map
            mode = "bo3_smoothed"

    p_a = _clamp(p_a, 0.05, 0.95)
    p_b = 1.0 - p_a

    return {
        "prob_a": round(p_a, 4),
        "prob_b": round(p_b, 4),
        "fair_odds_a": round(1.0 / p_a, 4),
        "fair_odds_b": round(1.0 / p_b, 4),
        "mode": mode,
        "per_map_probs": per_map_probs,
    }


def evaluate_bookmakers(
    odds: dict[str, list[float]] | None,
    prob_a: float,
    prob_b: float,
) -> dict[str, Any]:
    """Находит лучшую БК для каждой стороны, считает маржу и EV%, выбирает лучшего кандидата."""
    by_bk: dict[str, dict[str, Any]] = {}
    best_a: dict[str, Any] | None = None
    best_b: dict[str, Any] | None = None

    for bk_name, pair in (odds or {}).items():
        if not isinstance(pair, (list, tuple)) or len(pair) < 2:
            continue
        ka = _safe_float(pair[0])
        kb = _safe_float(pair[1])
        valid_a = ka is not None and ka > 1.0
        valid_b = kb is not None and kb > 1.0
        if not (valid_a or valid_b):
            continue

        margin_pct = None
        if valid_a and valid_b:
            margin_pct = round(((1.0 / ka) + (1.0 / kb) - 1.0) * 100.0, 2)

        ev_a = round((prob_a * ka - 1.0) * 100.0, 2) if valid_a else None
        ev_b = round((prob_b * kb - 1.0) * 100.0, 2) if valid_b else None

        by_bk[bk_name] = {
            "odds_a": round(ka, 3) if valid_a else None,
            "odds_b": round(kb, 3) if valid_b else None,
            "margin_pct": margin_pct,
            "ev_a_pct": ev_a,
            "ev_b_pct": ev_b,
        }

        if valid_a and (best_a is None or ka > best_a["odds"]):
            best_a = {
                "side": "A",
                "bookmaker": bk_name,
                "odds": round(ka, 3),
                "margin_pct": margin_pct,
                "ev_pct": ev_a,
                "prob": round(prob_a, 4),
            }
        if valid_b and (best_b is None or kb > best_b["odds"]):
            best_b = {
                "side": "B",
                "bookmaker": bk_name,
                "odds": round(kb, 3),
                "margin_pct": margin_pct,
                "ev_pct": ev_b,
                "prob": round(prob_b, 4),
            }

    best_candidate: dict[str, Any] | None = None
    if best_a and best_b:
        best_candidate = best_a if best_a["ev_pct"] >= best_b["ev_pct"] else best_b
    elif best_a:
        best_candidate = best_a
    elif best_b:
        best_candidate = best_b

    return {
        "by_bookmaker": by_bk,
        "best_a": best_a,
        "best_b": best_b,
        "best_candidate": best_candidate,
    }


def _analyze_pinnacle(
    pinnacle_open: list[float] | None,
    pinnacle_current: list[float] | None,
    pick_side: str | None,
) -> dict[str, Any]:
    if not (
        isinstance(pinnacle_open, (list, tuple))
        and len(pinnacle_open) >= 2
        and isinstance(pinnacle_current, (list, tuple))
        and len(pinnacle_current) >= 2
    ):
        return {"available": False}

    oa, ob = _safe_float(pinnacle_open[0]), _safe_float(pinnacle_open[1])
    ca, cb = _safe_float(pinnacle_current[0]), _safe_float(pinnacle_current[1])
    if not all(x is not None and x > 1.0 for x in (oa, ob, ca, cb)):
        return {"available": False}

    drop_a_pct = round((oa - ca) / oa * 100.0, 2)
    drop_b_pct = round((ob - cb) / ob * 100.0, 2)
    max_drop_pct = max(drop_a_pct, drop_b_pct)
    if pick_side == "A":
        drop_against_us_pct = drop_b_pct
    elif pick_side == "B":
        drop_against_us_pct = drop_a_pct
    else:
        drop_against_us_pct = 0.0

    return {
        "available": True,
        "open": [round(oa, 3), round(ob, 3)],
        "current": [round(ca, 3), round(cb, 3)],
        "drop_a_pct": drop_a_pct,
        "drop_b_pct": drop_b_pct,
        "max_drop_pct": max_drop_pct,
        "drop_against_us_pct": drop_against_us_pct,
    }


def compute_stake_pct(
    verdict: str,
    bankroll_stage: str,
    match_format: str,
    prob: float | None,
    odds: float | None,
    ev_pct: float | None,
    yellow_count: int,
) -> float:
    """Рассчитывает рекомендуемый размер ставки в % банка."""
    if verdict in ("SKIP", "WAIT_VETO") or prob is None or odds is None or odds <= 1.0 or ev_pct is None:
        return 0.0

    stage = str(bankroll_stage or "calibration").strip().lower()
    fmt = str(match_format or "BO3").strip().upper()

    if stage == "kelly":
        kelly = (prob * odds - 1.0) / (odds - 1.0)
        base = min(KELLY_MAX_STAKE_PCT, max(0.0, KELLY_FRACTION * kelly * 100.0))
    else:
        # Этап калибровки: флэт 1.0%, либо 1.5% на чистый BO3 с EV >= 10% и 0 жёлтых флагов
        if fmt == "BO3" and ev_pct >= 10.0 and yellow_count == 0:
            base = 1.5
        else:
            base = 1.0

    if verdict == "HALF_BET" or yellow_count == 1:
        base *= 0.5

    return round(base, 2)


def analyze_match(match_input: dict[str, Any]) -> dict[str, Any]:
    """Полный анализ тир-2/3 CS2 матча: Elo + HLTV + контекст + БК + Скептик + ставка."""
    tournament = str(match_input.get("tournament") or "").strip()
    fmt = str(match_input.get("format") or "BO3").strip().upper()
    if fmt not in ("BO1", "BO3"):
        fmt = "BO3"
    expected_maps = [_norm_map_name(m) for m in (match_input.get("expected_maps") or []) if _norm_map_name(m)]
    lineups_confirmed = bool(match_input.get("lineups_confirmed", True))
    suspicious_tournament = bool(match_input.get("suspicious_tournament", False))
    bankroll_stage = str(match_input.get("bankroll_stage") or "calibration").strip().lower()

    team_a = match_input.get("team_a") or {}
    team_b = match_input.get("team_b") or {}
    name_a = str(team_a.get("name") or "Team A").strip()
    name_b = str(team_b.get("name") or "Team B").strip()

    # 1. Эффективное FACEIT Elo
    elo_a, elo_b, delta_elo_base = compute_effective_elo_pair(
        team_a.get("players") or [],
        team_b.get("players") or [],
        match_format=fmt,
    )

    # 2. Поправки по HLTV и маппулу
    hltv_adj = compute_hltv_adjustments(team_a, team_b, expected_maps=expected_maps)

    # 3. Контекстные поправки
    ctx_adj = compute_context_adjustments(team_a, team_b)
    low_rel_a = ctx_adj["low_faceit_reliability_a"]
    low_rel_b = ctx_adj["low_faceit_reliability_b"]

    # Сжатие и взвешивание разницы FACEIT Elo (с учётом 5EWin/PW и разрыва классов HLTV)
    faceit_elo_weight, faceit_weight_reason = compute_faceit_elo_weight(
        elo_a,
        elo_b,
        hltv_adj,
        low_rel_a=low_rel_a,
        low_rel_b=low_rel_b,
    )
    delta_elo_compressed = round(
        FACEIT_ELO_SOFT_CAP * math.tanh(delta_elo_base / FACEIT_ELO_SOFT_CAP),
        2,
    )
    delta_elo_weighted = round(delta_elo_compressed * faceit_elo_weight, 2)
    if delta_elo_weighted == 0:
        delta_elo_weighted = 0.0

    # Суммарная разница Elo
    delta_non_map = round(
        delta_elo_weighted
        + hltv_adj["rating_elo"]
        + hltv_adj["rank_elo"]
        + hltv_adj["form_elo"]
        + ctx_adj["total"],
        2,
    )
    delta_total = round(delta_non_map + hltv_adj["mappool_elo"], 2)

    # 4. Вероятности и справедливый кэф
    probs = compute_match_probabilities(
        delta_non_map=delta_non_map,
        mappool_elo=hltv_adj["mappool_elo"],
        match_format=fmt,
        expected_maps=expected_maps,
        per_map_elo=hltv_adj["per_map_elo"],
    )

    # 5. Сравнение с БК
    market = evaluate_bookmakers(match_input.get("odds"), probs["prob_a"], probs["prob_b"])
    best = market["best_candidate"]
    pick_side = best["side"] if best else None
    pick_team = name_a if pick_side == "A" else (name_b if pick_side == "B" else None)

    # 6. Фильтр Скептика
    red_flags: list[str] = []
    yellow_flags: list[str] = []
    notes: list[str] = []
    ev_anomaly = False

    if suspicious_tournament:
        red_flags.append("Сомнительный турнир (высокий риск 322/договорных матчей)")

    if not lineups_confirmed:
        red_flags.append("Составы команд не подтверждены")

    if ctx_adj["standin_a"] == "unknown":
        red_flags.append(f"Неизвестный стендин у {name_a}")
    if ctx_adj["standin_b"] == "unknown":
        red_flags.append(f"Неизвестный стендин у {name_b}")

    low_rel_teams: list[str] = []
    if low_rel_a:
        low_rel_teams.append(name_a)
    if low_rel_b:
        low_rel_teams.append(name_b)

    faceit_exempt_a = low_rel_a and hltv_adj["has_hltv_a"]
    faceit_exempt_b = low_rel_b and hltv_adj["has_hltv_b"]

    if low_rel_teams:
        notes.append(
            f"Региональная платформа 5EWin/PW ({', '.join(low_rel_teams)}): "
            f"вес FACEIT Elo снижен до {int(round(faceit_elo_weight * 100))}%, "
            "faceit_maps исключены — расчёт опирается на HLTV/форму"
        )

    missing_all_a = (elo_a["valid_count"] == 0) and not faceit_exempt_a
    missing_all_b = (elo_b["valid_count"] == 0) and not faceit_exempt_b
    checked_unreliable = (0 if faceit_exempt_a else elo_a["unreliable_count"]) + (
        0 if faceit_exempt_b else elo_b["unreliable_count"]
    )
    checked_missing = (0 if faceit_exempt_a else elo_a["missing_count"]) + (
        0 if faceit_exempt_b else elo_b["missing_count"]
    )
    checked_stale90 = (0 if faceit_exempt_a else elo_a["stale_90_count"]) + (
        0 if faceit_exempt_b else elo_b["stale_90_count"]
    )

    if missing_all_a or missing_all_b:
        missing_names = []
        if missing_all_a:
            missing_names.append(name_a)
        if missing_all_b:
            missing_names.append(name_b)
        if (missing_all_a and low_rel_a) or (missing_all_b and low_rel_b):
            red_flags.append(
                f"Отсутствуют данные FACEIT Elo и HLTV по команде ({', '.join(missing_names)})"
            )
        else:
            red_flags.append("Отсутствуют данные FACEIT Elo по одной из команд")
    elif checked_unreliable >= 2:
        parts = []
        if checked_missing > 0:
            parts.append(f"нет FACEIT у {checked_missing}")
        if checked_stale90 > 0:
            parts.append(f"не играли >{STALE_RED_DAYS}д у {checked_stale90}")
        no_hltv_low_rel = (low_rel_a and not hltv_adj["has_hltv_a"]) or (low_rel_b and not hltv_adj["has_hltv_b"])
        suffix = " (и не заполнены данные HLTV)" if no_hltv_low_rel else ""
        red_flags.append(f"Не хватает актуального FACEIT у {checked_unreliable} игроков ({', '.join(parts)}){suffix}")

    for nm, exempt, elo_info in ((name_a, faceit_exempt_a, elo_a), (name_b, faceit_exempt_b, elo_b)):
        if exempt and (elo_info["valid_count"] == 0 or elo_info["unreliable_count"] >= 2):
            notes.append(
                f"У {nm} неполный/устаревший FACEIT ({elo_info['valid_count']}/5), "
                "но включён режим 5EWin/PW и заполнены данные HLTV — красный флаг по FACEIT снят"
            )

    pinnacle = _analyze_pinnacle(
        match_input.get("pinnacle_open"),
        match_input.get("pinnacle_current"),
        pick_side=pick_side,
    )
    if pinnacle.get("available"):
        if pinnacle["max_drop_pct"] >= PINNACLE_DROP_ANY_PCT:
            red_flags.append(
                f"Аномальный прогруз Pinnacle на {pinnacle['max_drop_pct']:.1f}% (порог {PINNACLE_DROP_ANY_PCT:.0f}%)"
            )
        elif pinnacle["drop_against_us_pct"] >= PINNACLE_DROP_AGAINST_PCT:
            red_flags.append(
                f"Прогруз Pinnacle против нашей ставки на {pinnacle['drop_against_us_pct']:.1f}% "
                f"(порог {PINNACLE_DROP_AGAINST_PCT:.0f}%)"
            )

    min_ev = MIN_EV_BO1_PCT if fmt == "BO1" else MIN_EV_BO3_PCT
    if best is None:
        red_flags.append("Не переданы валидные коэффициенты БК")
    else:
        best_odds = best["odds"]
        best_ev = best["ev_pct"]

        if best_odds < MIN_ODDS or best_odds > MAX_ODDS:
            red_flags.append(f"Кэф {best_odds:.2f} вне рабочего диапазона [{MIN_ODDS:.2f}, {MAX_ODDS:.2f}]")

        if best_ev < min_ev:
            red_flags.append(f"Недостаточный перевес EV ({best_ev:+.1f}% < порога +{min_ev:.0f}% для {fmt})")

        # Низкая мотивация у выбранной команды
        pick_mot = ctx_adj["motivation_a"] if pick_side == "A" else ctx_adj["motivation_b"]
        if pick_mot == "low":
            red_flags.append(f"Низкая мотивация у выбранной команды ({pick_team})")

        # Особый флаг тревоги: EV > 22%
        if best_ev > EV_ANOMALY_YELLOW_PCT:
            ev_anomaly = True
            msg = (
                f"Подозрительно большой разрыв с рынком (EV {best_ev:+.1f}%) — "
                "проверь новости/составы/322"
            )
            if best_ev > EV_ANOMALY_RED_PCT:
                red_flags.append(msg)
            else:
                yellow_flags.append(msg)

        # Жёлтые флаги
        pick_mt = ctx_adj["matches_together_a"] if pick_side == "A" else ctx_adj["matches_together_b"]
        opp_mt = ctx_adj["matches_together_b"] if pick_side == "A" else ctx_adj["matches_together_a"]
        opp_team = name_b if pick_side == "A" else name_a
        if pick_mt is not None and pick_mt < NEW_MIX_THRESHOLD:
            yellow_flags.append(f"Свежий микс: {pick_team} ({pick_mt} официалок вместе)")
        elif opp_mt is not None and opp_mt < 5:
            yellow_flags.append(f"Соперник — совсем свежий микс: {opp_team} ({opp_mt} официалок)")

        ping_against = (pick_side == "A" and ctx_adj["net_ping"] < 0) or (
            pick_side == "B" and ctx_adj["net_ping"] > 0
        )
        if ping_against:
            yellow_flags.append(f"Разница пинга против нашей команды ({pick_team})")

        pick_fatigue = ctx_adj["fatigue_a"] if pick_side == "A" else ctx_adj["fatigue_b"]
        if pick_fatigue:
            yellow_flags.append(f"Усталость выбранной команды ({pick_team})")

    # Мягкое предупреждение при отсутствии статистики HLTV
    missing_hltv_teams = []
    if not hltv_adj["has_hltv_a"]:
        missing_hltv_teams.append(name_a)
    if not hltv_adj["has_hltv_b"]:
        missing_hltv_teams.append(name_b)
    if missing_hltv_teams:
        yellow_flags.append(
            f"Нет статистики HLTV ({', '.join(missing_hltv_teams)}) — оценка опирается на FACEIT"
        )

    # Итоговый вердикт
    wait_veto_triggered = (
        fmt == "BO1"
        and not expected_maps
        and abs(delta_total) < BO1_CLOSE_DELTA_THRESHOLD
    )
    if red_flags or len(yellow_flags) >= 2:
        verdict = "SKIP"
    elif wait_veto_triggered:
        verdict = "WAIT_VETO"
    elif len(yellow_flags) == 1:
        verdict = "HALF_BET"
    else:
        verdict = "BET"

    # 7. Размер ставки
    stake_pct = compute_stake_pct(
        verdict=verdict,
        bankroll_stage=bankroll_stage,
        match_format=fmt,
        prob=best["prob"] if best else None,
        odds=best["odds"] if best else None,
        ev_pct=best["ev_pct"] if best else None,
        yellow_count=len(yellow_flags),
    )

    result: dict[str, Any] = {
        "tournament": tournament,
        "format": fmt,
        "match_time": str(match_input.get("match_time") or match_input.get("start_time") or "").strip(),
        "expected_maps": expected_maps,
        "bankroll_stage": bankroll_stage,
        "team_a": {
            "name": name_a,
            **elo_a,
            "low_faceit_reliability": low_rel_a,
            "hltv": {
                "has_data": hltv_adj["has_hltv_a"],
                "rank": hltv_adj["rank_a"],
                "effective_rank": hltv_adj["effective_rank_a"],
                "unranked_inferred": hltv_adj["unranked_inferred_a"],
                "avg_rating": hltv_adj["rating_a"],
                "recent_form": hltv_adj["form_a"],
                "maps": hltv_adj["maps_resolved_a"],
                "standin_info": ctx_adj["standin_a"],
                "matches_together": ctx_adj["matches_together_a"],
            },
        },
        "team_b": {
            "name": name_b,
            **elo_b,
            "low_faceit_reliability": low_rel_b,
            "hltv": {
                "has_data": hltv_adj["has_hltv_b"],
                "rank": hltv_adj["rank_b"],
                "effective_rank": hltv_adj["effective_rank_b"],
                "unranked_inferred": hltv_adj["unranked_inferred_b"],
                "avg_rating": hltv_adj["rating_b"],
                "recent_form": hltv_adj["form_b"],
                "maps": hltv_adj["maps_resolved_b"],
                "standin_info": ctx_adj["standin_b"],
                "matches_together": ctx_adj["matches_together_b"],
            },
        },
        "adjustments": {
            "delta_elo_base": delta_elo_base,
            "delta_elo_compressed": delta_elo_compressed,
            "faceit_elo_weight": faceit_elo_weight,
            "delta_elo_weighted": delta_elo_weighted,
            "faceit_weight_reason": faceit_weight_reason,
            "low_faceit_reliability_teams": low_rel_teams,
            "hltv": {
                "rating_elo": hltv_adj["rating_elo"],
                "rank_elo": hltv_adj["rank_elo"],
                "form_elo": hltv_adj["form_elo"],
                "mappool_elo": hltv_adj["mappool_elo"],
                "mappool_mode": hltv_adj["mappool_mode"],
                "per_map_elo": hltv_adj["per_map_elo"],
                "effective_rank_a": hltv_adj["effective_rank_a"],
                "effective_rank_b": hltv_adj["effective_rank_b"],
                "unranked_inferred_a": hltv_adj["unranked_inferred_a"],
                "unranked_inferred_b": hltv_adj["unranked_inferred_b"],
                "total": hltv_adj["total"],
            },
            "context": {
                "standin_elo": ctx_adj["standin_elo"],
                "synergy_elo": ctx_adj["synergy_elo"],
                "ping_elo": ctx_adj["ping_elo"],
                "motivation_elo": ctx_adj["motivation_elo"],
                "fatigue_elo": ctx_adj["fatigue_elo"],
                "total": ctx_adj["total"],
            },
            "delta_non_map": delta_non_map,
            "delta_total": delta_total,
        },
        "probabilities": probs,
        "market": market,
        "pinnacle": pinnacle,
        "recommendation": {
            "verdict": verdict,
            "verdict_ru": VERDICT_RU[verdict],
            "pick_side": pick_side,
            "pick_team": pick_team,
            "bookmaker": best["bookmaker"] if best else None,
            "odds": best["odds"] if best else None,
            "fair_odds": (
                probs["fair_odds_a"] if pick_side == "A" else (probs["fair_odds_b"] if pick_side == "B" else None)
            ),
            "prob": best["prob"] if best else None,
            "ev_pct": best["ev_pct"] if best else None,
            "stake_pct": stake_pct,
        },
        "skeptic": {
            "red_flags": red_flags,
            "yellow_flags": yellow_flags,
            "notes": notes,
            "ev_anomaly": ev_anomaly,
            "wait_veto": wait_veto_triggered,
            "lineups_confirmed": lineups_confirmed,
            "suspicious_tournament": suspicious_tournament,
        },
    }
    return result


def _fmt_signed(val: float) -> str:
    if abs(val) < 0.5:
        return "+0"
    sign = "+" if val >= 0 else "−"
    return f"{sign}{abs(val):.0f}"


def _format_team_hltv_line(team: dict[str, Any]) -> str:
    h = team.get("hltv") or {}
    unranked_suffix = ""
    if h.get("unranked_inferred") and h.get("effective_rank") is not None:
        unranked_suffix = f"без ранга HLTV (~#{h['effective_rank']})"
    low_rel_suffix = "5EWin/PW (снижен вес FACEIT)" if team.get("low_faceit_reliability") else ""

    if not h.get("has_data"):
        extra = [x for x in (unranked_suffix, low_rel_suffix) if x]
        tail = (" | " + " | ".join(extra)) if extra else ""
        return f"  - {team['name']}: нет данных HLTV{tail}"
    parts = []
    if h.get("rank") is not None:
        parts.append(f"ранг #{h['rank']}")
    if h.get("avg_rating") is not None:
        parts.append(f"рейтинг {h['avg_rating']:.2f}")
    if h.get("recent_form"):
        parts.append(f"форма {''.join(h['recent_form'][-5:])}")
    maps = h.get("maps") or {}
    hltv_maps = [
        (m, d) for m, d in maps.items() if d.get("source") == "hltv"
    ]
    if not hltv_maps:
        hltv_maps = [
            (m, d)
            for m, d in maps.items()
            if d.get("source") in ("hltv_low_sample", "blended")
        ]
    if hltv_maps:
        top_m = sorted(hltv_maps, key=lambda x: (x[1]["winrate"], x[1]["played"]), reverse=True)[:2]
        m_str = ", ".join(f"{m} {d['winrate']*100:.0f}%({d['played']})" for m, d in top_m)
        parts.append(f"лучшие карты: {m_str}")
    if unranked_suffix:
        parts.append(unranked_suffix)
    if low_rel_suffix:
        parts.append(low_rel_suffix)
    if not parts:
        return f"  - {team['name']}: нет данных HLTV"
    return f"  - {team['name']}: " + " | ".join(parts)


def format_recommendation_card(result: dict[str, Any]) -> str:
    """Формирует читаемую «Карточку рекомендации» на простом русском языке."""
    ta = result["team_a"]
    tb = result["team_b"]
    adj = result["adjustments"]
    hltv = adj["hltv"]
    ctx = adj["context"]
    probs = result["probabilities"]
    rec = result["recommendation"]
    sk = result["skeptic"]
    market = result["market"]
    pin = result["pinnacle"]

    header_parts = [f"{ta['name']} vs {tb['name']}"]
    if result.get("tournament"):
        header_parts.append(result["tournament"])
    header_parts.append(result["format"])
    if result.get("match_time"):
        header_parts.append(result["match_time"])
    if result.get("expected_maps"):
        header_parts.append("карты: " + ", ".join(result["expected_maps"]))

    verdict = rec["verdict"]
    if verdict == "BET":
        verdict_line = f"🟢 СТАВКА — Победа {rec['pick_team']} ({rec['stake_pct']:.2f}% банка)"
    elif verdict == "HALF_BET":
        verdict_line = f"🟠 0.5 СТАВКИ — Победа {rec['pick_team']} ({rec['stake_pct']:.2f}% банка)"
    elif verdict == "WAIT_VETO":
        verdict_line = (
            f"🟡 ЖДАТЬ ВЕТО КАРТ — близкий BO1 без карт "
            f"(предварительно: {rec['pick_team']}, EV {rec['ev_pct']:+.1f}%)"
        )
    else:
        reasons = sk["red_flags"] if sk["red_flags"] else sk["yellow_flags"]
        reason_str = reasons[0] if reasons else "не прошла фильтры Скептика"
        verdict_line = f"🔴 ПРОПУСК — {reason_str}"

    # Elo строка
    elo_a_str = f"{ta['elo_avg']:.0f} ({ta['elo_eff']:.0f})" if ta["elo_avg"] is not None else "н/д"
    elo_b_str = f"{tb['elo_avg']:.0f} ({tb['elo_eff']:.0f})" if tb["elo_avg"] is not None else "н/д"
    elo_w = adj.get("faceit_elo_weight", 1.0)
    delta_elo_w = adj.get("delta_elo_weighted", adj["delta_elo_base"])
    low_rel_teams = adj.get("low_faceit_reliability_teams") or []
    w_pct = int(round(elo_w * 100))

    if low_rel_teams:
        elo_line = (
            f"• FACEIT Elo (ср. / эфф.): {elo_a_str} vs {elo_b_str} → "
            f"Δ {_fmt_signed(delta_elo_w)} (сырой {_fmt_signed(adj['delta_elo_base'])}, "
            f"вес {w_pct}% — региональная платформа 5EWin/PW, опора на HLTV/форму)"
        )
    elif elo_w < 0.999 or abs(delta_elo_w - adj["delta_elo_base"]) >= 5.0:
        reason_lbl = ", поправка на разрыв класса HLTV" if adj.get("faceit_weight_reason") == "hltv_tier_gap" else ""
        elo_line = (
            f"• FACEIT Elo (ср. / эфф.): {elo_a_str} vs {elo_b_str} → "
            f"Δ {_fmt_signed(delta_elo_w)} (сырой {_fmt_signed(adj['delta_elo_base'])}, вес {w_pct}%{reason_lbl})"
        )
    else:
        elo_line = f"• FACEIT Elo (ср. / эфф.): {elo_a_str} vs {elo_b_str} → Δ {_fmt_signed(delta_elo_w)}"

    # БК строка
    pick_side = rec["pick_side"]
    bk_lines_other = []
    if pick_side in ("A", "B"):
        key = "odds_a" if pick_side == "A" else "odds_b"
        for bk_name, info in market["by_bookmaker"].items():
            if bk_name == rec["bookmaker"]:
                continue
            if info.get(key) is not None:
                bk_lines_other.append(f"{bk_name} {info[key]:.2f}")
    if rec["bookmaker"] and rec["odds"] is not None:
        best_info = market["by_bookmaker"].get(rec["bookmaker"], {})
        margin_txt = f", маржа {best_info['margin_pct']:.1f}%" if best_info.get("margin_pct") is not None else ""
        other_txt = f" | др.: {', '.join(bk_lines_other)}" if bk_lines_other else ""
        bk_line = f"• Лучший кэф БК ({rec['pick_team']}): {rec['odds']:.2f} ({rec['bookmaker']}{margin_txt}){other_txt}"
        ev_line = f"• Перевес (EV): {rec['ev_pct']:+.1f}% | Режим банка: {result['bankroll_stage']}"
    else:
        bk_line = "• Лучший кэф БК: нет данных"
        ev_line = "• Перевес (EV): н/д"

    # Ключевые факты
    facts: list[str] = []
    if low_rel_teams:
        facts.append(
            f"Региональная платформа 5EWin/PW ({', '.join(low_rel_teams)}): "
            f"вес FACEIT Elo снижен до {w_pct}%, расчёт опирается на HLTV/форму."
        )
    if hltv.get("unranked_inferred_a") or hltv.get("unranked_inferred_b"):
        unr_name = ta["name"] if hltv.get("unranked_inferred_a") else tb["name"]
        unr_rank = hltv["effective_rank_a"] if hltv.get("unranked_inferred_a") else hltv["effective_rank_b"]
        facts.append(
            f"{unr_name} без рейтинга HLTV (принято ~#{unr_rank}): вклад ранга {_fmt_signed(hltv['rank_elo'])} Elo."
        )
    if ta["weak_link_penalty"] > 0:
        facts.append(
            f"У {ta['name']} слабое звено ({ta['elo_min']:.0f} Elo при ср. {ta['elo_avg']:.0f}, штраф −{ta['weak_link_penalty']:.0f})."
        )
    if tb["weak_link_penalty"] > 0:
        facts.append(
            f"У {tb['name']} слабое звено ({tb['elo_min']:.0f} Elo при ср. {tb['elo_avg']:.0f}, штраф −{tb['weak_link_penalty']:.0f})."
        )
    if ta["star_bonus"] > 0:
        facts.append(f"У {ta['name']} есть звезда {ta['elo_max']:.0f} Elo (+{ta['star_bonus']:.0f} в {result['format']}).")
    if tb["star_bonus"] > 0:
        facts.append(f"У {tb['name']} есть звезда {tb['elo_max']:.0f} Elo (+{tb['star_bonus']:.0f} в {result['format']}).")
    if hltv["per_map_elo"]:
        m_summary = ", ".join(f"{m} ({_fmt_signed(v)})" for m, v in hltv["per_map_elo"].items())
        facts.append(f"Баланс по ожидаемым картам: {m_summary}.")
    if ctx["total"] != 0:
        facts.append(
            f"Контекст даёт {_fmt_signed(ctx['total'])} Elo "
            f"(стендины {_fmt_signed(ctx['standin_elo'])}, микс {_fmt_signed(ctx['synergy_elo'])}, "
            f"пинг {_fmt_signed(ctx['ping_elo'])}, мотивация {_fmt_signed(ctx['motivation_elo'])}, "
            f"усталость {_fmt_signed(ctx['fatigue_elo'])})."
        )
    if not facts:
        facts.append("Составы ровные, без выраженных контекстных перекосов.")

    # Pinnacle строка
    if pin.get("available"):
        pin_txt = (
            f"{pin['open'][0]:.2f}/{pin['open'][1]:.2f} → {pin['current'][0]:.2f}/{pin['current'][1]:.2f} "
            f"(макс. падение {pin['max_drop_pct']:.1f}%)"
        )
    else:
        pin_txt = "не указана"

    lines = [
        f"МАТЧ: {' | '.join(header_parts)}",
        f"ВЕРДИКТ: {verdict_line}",
        "",
        "МАТЕМАТИКА:",
        elo_line,
        (
            f"• Статистика HLTV: рейтинг {_fmt_signed(hltv['rating_elo'])}, "
            f"ранг {_fmt_signed(hltv['rank_elo'])}, форма {_fmt_signed(hltv['form_elo'])}, "
            f"маппул {_fmt_signed(hltv['mappool_elo'])} → Итого HLTV {_fmt_signed(hltv['total'])}"
        ),
        _format_team_hltv_line(ta),
        _format_team_hltv_line(tb),
        f"• Контекст (стендины/микс/пинг/мотивация/усталость): {_fmt_signed(ctx['total'])} → Итоговый Δ {_fmt_signed(adj['delta_total'])}",
        (
            f"• Оценка модели: {probs['prob_a']*100:.1f}% vs {probs['prob_b']*100:.1f}% → "
            f"Справедливый кэф: {probs['fair_odds_a']:.2f} vs {probs['fair_odds_b']:.2f}"
        ),
        bk_line,
        ev_line,
        "",
        "КЛЮЧЕВЫЕ ФАКТЫ:",
    ]
    for idx, fact in enumerate(facts[:4], 1):
        lines.append(f"{idx}. {fact}")

    lines.extend([
        "",
        "ПРОВЕРКА СКЕПТИКА:",
        f"• Красных флагов ({len(sk['red_flags'])}): " + ("; ".join(sk["red_flags"]) if sk["red_flags"] else "нет"),
        f"• Жёлтых флагов ({len(sk['yellow_flags'])}): " + ("; ".join(sk["yellow_flags"]) if sk["yellow_flags"] else "нет"),
    ])
    if sk.get("notes"):
        lines.append(f"• Заметки ({len(sk['notes'])}): " + "; ".join(sk["notes"]))
    lines.append(f"• Линия Pinnacle: {pin_txt}")
    return "\n".join(lines)
