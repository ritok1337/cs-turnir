"""Журнал ставок и пропусков в CSV (разделитель ';', кодировка utf-8-sig).

Сохраняет каждый разобранный матч (как ставки BET/HALF_BET, так и пропуски
SKIP/WAIT_VETO), позволяет фиксировать исход и линию закрытия (CLV),
а также считать сводную статистику (винрейт, PnL в % банка, ROI, средний CLV).

Только стандартная библиотека Python 3.9+.
"""
from __future__ import annotations

import csv
import datetime
import os
import sys
import tempfile
import uuid
from typing import Any

FIELDNAMES = [
    "id",
    "timestamp",
    "tournament",
    "format",
    "match",
    "team_a",
    "team_b",
    "elo_eff_a",
    "elo_eff_b",
    "delta_elo_adj",
    "pick_side",
    "pick_team",
    "verdict",
    "p_model",
    "fair_odds",
    "bookmaker",
    "taken_odds",
    "closing_odds",
    "ev_pct",
    "flags",
    "stake_pct",
    "outcome",
    "pnl_pct",
    "clv_pct",
    "note",
]

NUMERIC_FIELDS = {
    "elo_eff_a",
    "elo_eff_b",
    "delta_elo_adj",
    "p_model",
    "fair_odds",
    "taken_odds",
    "closing_odds",
    "ev_pct",
    "stake_pct",
    "pnl_pct",
    "clv_pct",
}

VALID_OUTCOMES = {"WIN", "LOSS", "VOID"}


def default_journal_path() -> str:
    """Возвращает путь к CSV-журналу: CS_ELO_RESULTS/bets_journal.csv или results/bets_journal.csv."""
    env = os.environ.get("CS_ELO_RESULTS")
    if env:
        return os.path.join(env, "bets_journal.csv")
    if getattr(sys, "frozen", False):
        return os.path.join(os.path.expanduser("~"), "Documents", "CS Elo", "bets_journal.csv")
    app_dir = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(app_dir)
    if os.access(root, os.W_OK):
        return os.path.join(root, "results", "bets_journal.csv")
    return os.path.join(os.path.expanduser("~"), "Documents", "CS Elo", "bets_journal.csv")


def _resolve_path(path: str | os.PathLike[str] | None) -> str:
    return os.fspath(path) if path is not None else default_journal_path()


def _fmt_num(value: Any, decimals: int = 4) -> str:
    if value is None or value == "":
        return ""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return ""
    return f"{num:.{decimals}f}".rstrip("0").rstrip(".") if decimals > 0 else f"{num:.0f}"


def _parse_num(raw: Any) -> float | None:
    if raw is None:
        return None
    txt = str(raw).strip()
    if not txt:
        return None
    try:
        return float(txt)
    except ValueError:
        return None


def _deserialize_row(raw_row: dict[str, str]) -> dict[str, Any]:
    row: dict[str, Any] = {}
    for col in FIELDNAMES:
        val = raw_row.get(col, "")
        if col in NUMERIC_FIELDS:
            row[col] = _parse_num(val)
        else:
            row[col] = val.strip() if isinstance(val, str) else ""
    return row


def _serialize_row(row: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for col in FIELDNAMES:
        val = row.get(col)
        if col in NUMERIC_FIELDS:
            decimals = 4 if col in ("p_model", "fair_odds", "pnl_pct") else 2
            if col in ("taken_odds", "closing_odds"):
                decimals = 3
            out[col] = _fmt_num(val, decimals=decimals)
        else:
            out[col] = "" if val is None else str(val)
    return out


def _build_flags_string(result: dict[str, Any]) -> str:
    sk = result.get("skeptic") or {}
    parts: list[str] = []
    for f in sk.get("red_flags") or []:
        parts.append(f"[RED] {f}")
    for f in sk.get("yellow_flags") or []:
        parts.append(f"[YELLOW] {f}")
    if sk.get("wait_veto"):
        parts.append("[WAIT_VETO]")
    return " | ".join(parts)


def append_entry(
    result: dict[str, Any],
    path: str | os.PathLike[str] | None = None,
    note: str = "",
) -> dict[str, Any]:
    """Добавляет запись прогноза (ставки или пропуска) в CSV-журнал и возвращает её."""
    target = _resolve_path(path)
    parent = os.path.dirname(os.path.abspath(target))
    if parent:
        os.makedirs(parent, exist_ok=True)

    now = datetime.datetime.now()
    entry_id = f"{now.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
    timestamp = now.strftime("%Y-%m-%d %H:%M:%S")

    ta = result.get("team_a") or {}
    tb = result.get("team_b") or {}
    adj = result.get("adjustments") or {}
    rec = result.get("recommendation") or {}

    name_a = str(ta.get("name") or "Team A")
    name_b = str(tb.get("name") or "Team B")

    entry: dict[str, Any] = {
        "id": entry_id,
        "timestamp": timestamp,
        "tournament": str(result.get("tournament") or ""),
        "format": str(result.get("format") or ""),
        "match": f"{name_a} vs {name_b}",
        "team_a": name_a,
        "team_b": name_b,
        "elo_eff_a": _parse_num(ta.get("elo_eff")),
        "elo_eff_b": _parse_num(tb.get("elo_eff")),
        "delta_elo_adj": _parse_num(adj.get("delta_total")),
        "pick_side": str(rec.get("pick_side") or ""),
        "pick_team": str(rec.get("pick_team") or ""),
        "verdict": str(rec.get("verdict") or "SKIP"),
        "p_model": _parse_num(rec.get("prob")),
        "fair_odds": _parse_num(rec.get("fair_odds")),
        "bookmaker": str(rec.get("bookmaker") or ""),
        "taken_odds": _parse_num(rec.get("odds")),
        "closing_odds": None,
        "ev_pct": _parse_num(rec.get("ev_pct")),
        "flags": _build_flags_string(result),
        "stake_pct": _parse_num(rec.get("stake_pct")) or 0.0,
        "outcome": "",
        "pnl_pct": None,
        "clv_pct": None,
        "note": str(note or "").strip(),
    }

    file_exists = os.path.exists(target) and os.path.getsize(target) > 0
    mode = "a" if file_exists else "w"
    encoding = "utf-8" if file_exists else "utf-8-sig"

    with open(target, mode, encoding=encoding, newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDNAMES, delimiter=";")
        if not file_exists:
            writer.writeheader()
        writer.writerow(_serialize_row(entry))

    return entry


def load_entries(path: str | os.PathLike[str] | None = None) -> list[dict[str, Any]]:
    """Загружает все записи из CSV-журнала."""
    target = _resolve_path(path)
    if not os.path.exists(target) or os.path.getsize(target) == 0:
        return []

    entries: list[dict[str, Any]] = []
    with open(target, "r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh, delimiter=";")
        for raw_row in reader:
            if not raw_row or not any(v for v in raw_row.values()):
                continue
            entries.append(_deserialize_row(raw_row))
    return entries


def _write_all_entries(target: str, entries: list[dict[str, Any]]) -> None:
    parent = os.path.dirname(os.path.abspath(target))
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".journal_", suffix=".csv", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=FIELDNAMES, delimiter=";")
            writer.writeheader()
            for entry in entries:
                writer.writerow(_serialize_row(entry))
        os.replace(tmp_path, target)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def settle_entry(
    entry_id: str,
    outcome: str,
    closing_odds: float | None = None,
    path: str | os.PathLike[str] | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Фиксирует исход (WIN/LOSS/VOID), считает pnl_pct и clv_pct и обновляет CSV."""
    norm_outcome = str(outcome or "").strip().upper()
    if norm_outcome not in VALID_OUTCOMES:
        raise ValueError(f"Недопустимый исход '{outcome}': ожидается один из {sorted(VALID_OUTCOMES)}")

    target = _resolve_path(path)
    entries = load_entries(target)
    updated: dict[str, Any] | None = None

    for entry in entries:
        if entry["id"] != entry_id:
            continue

        stake = entry["stake_pct"] or 0.0
        taken = entry["taken_odds"]

        if stake <= 0.0 or norm_outcome == "VOID":
            pnl_pct = 0.0
        elif norm_outcome == "WIN":
            if taken is None or taken <= 1.0:
                pnl_pct = 0.0
            else:
                pnl_pct = round(stake * (taken - 1.0), 4)
        else:  # LOSS
            pnl_pct = round(-stake, 4)

        close_val = _parse_num(closing_odds) if closing_odds is not None else entry["closing_odds"]
        if close_val is not None and close_val > 0.0 and taken is not None and taken > 0.0:
            clv_pct = round((taken / close_val - 1.0) * 100.0, 2)
        else:
            clv_pct = entry["clv_pct"]

        entry["outcome"] = norm_outcome
        entry["pnl_pct"] = pnl_pct
        entry["closing_odds"] = close_val
        entry["clv_pct"] = clv_pct
        if note is not None:
            entry["note"] = str(note).strip()

        updated = entry
        break

    if updated is None:
        raise KeyError(f"Запись с id='{entry_id}' не найдена в журнале '{target}'")

    _write_all_entries(target, entries)
    return updated


def compute_summary(path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Считает сводную статистику по журналу ставок и пропусков."""
    entries = load_entries(path)

    total_entries = len(entries)
    bets = [e for e in entries if (e["stake_pct"] or 0.0) > 0.0 or e["verdict"] in ("BET", "HALF_BET")]
    skips = [e for e in entries if e not in bets]

    settled_bets = [e for e in bets if e["outcome"] in VALID_OUTCOMES]
    pending_bets = [e for e in bets if e["outcome"] not in VALID_OUTCOMES]

    wins = sum(1 for e in settled_bets if e["outcome"] == "WIN")
    losses = sum(1 for e in settled_bets if e["outcome"] == "LOSS")
    voids = sum(1 for e in settled_bets if e["outcome"] == "VOID")

    decided = wins + losses
    winrate_pct = round((wins / decided) * 100.0, 2) if decided > 0 else None

    total_pnl_pct = round(sum((e["pnl_pct"] or 0.0) for e in settled_bets), 4)
    total_staked_pct = round(
        sum((e["stake_pct"] or 0.0) for e in settled_bets if e["outcome"] in ("WIN", "LOSS")),
        4,
    )
    roi_pct = round((total_pnl_pct / total_staked_pct) * 100.0, 2) if total_staked_pct > 0 else None

    clv_values = [e["clv_pct"] for e in bets if e["clv_pct"] is not None]
    avg_clv_pct = round(sum(clv_values) / len(clv_values), 2) if clv_values else None

    # Аудит пропусков (помогает проверять, спасает ли чек-лист Скептика деньги)
    skip_wins = sum(1 for e in skips if e["outcome"] == "WIN")
    skip_losses = sum(1 for e in skips if e["outcome"] == "LOSS")

    return {
        "total_entries": total_entries,
        "total_bets": len(bets),
        "total_skips": len(skips),
        "settled_bets": len(settled_bets),
        "pending_bets": len(pending_bets),
        "wins": wins,
        "losses": losses,
        "voids": voids,
        "winrate_pct": winrate_pct,
        "total_staked_pct": total_staked_pct,
        "total_pnl_pct": total_pnl_pct,
        "roi_pct": roi_pct,
        "avg_clv_pct": avg_clv_pct,
        "skip_wins": skip_wins,
        "skip_losses": skip_losses,
    }
