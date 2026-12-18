"""Unit-тесты для математической модели (app/betting_model.py) и журнала (app/journal.py)."""
from __future__ import annotations

import copy
import os
import tempfile
import unittest

from app.betting_model import (
    analyze_match,
    compute_effective_elo_pair,
    compute_hltv_adjustments,
    compute_match_probabilities,
    format_recommendation_card,
    map_win_prob,
)
from app.journal import (
    append_entry,
    compute_summary,
    default_journal_path,
    load_entries,
    settle_entry,
)


def _make_players(elos, verified=True, stale_days=5, faceit_maps=None):
    players = []
    for i, elo in enumerate(elos):
        p = {
            "nick": f"p{i + 1}",
            "elo": elo,
            "verified": verified,
            "bench": False,
            "stale_days": stale_days,
        }
        if faceit_maps is not None:
            p["faceit_maps"] = copy.deepcopy(faceit_maps)
        players.append(p)
    return players


def _base_match():
    """Чистый валидный BO3 матч с перевесом Team A (~68-70%, fair ~1.45, EV ~+11-13%)."""
    return {
        "tournament": "CCT Europe Series",
        "format": "BO3",
        "match_time": "19:00 МСК",
        "expected_maps": ["mirage", "ancient", "nuke"],
        "team_a": {
            "name": "Alpha Squad",
            "players": _make_players([2980, 2960, 2940, 2920, 2900]),
            "hltv": {
                "rank": 55,
                "avg_rating": 1.06,
                "recent_form": ["W", "W", "L", "W", "L"],
                "maps": {
                    "mirage": {"played": 12, "winrate": 0.62},
                    "ancient": {"played": 10, "winrate": 0.55},
                    "nuke": {"played": 8, "winrate": 0.48},
                },
                "standin_info": "none",
                "matches_together": 35,
            },
            "context": {
                "ping_advantage": 0,
                "motivation": "high",
                "fatigue": False,
            },
        },
        "team_b": {
            "name": "Beta Mix",
            "players": _make_players([2910, 2890, 2880, 2870, 2850]),
            "hltv": {
                "rank": 80,
                "avg_rating": 1.04,
                "recent_form": ["L", "W", "L", "W", "L"],
                "maps": {
                    "mirage": {"played": 10, "winrate": 0.48},
                    "ancient": {"played": 9, "winrate": 0.50},
                    "nuke": {"played": 8, "winrate": 0.52},
                },
                "standin_info": "none",
                "matches_together": 25,
            },
            "context": {
                "ping_advantage": 0,
                "motivation": "normal",
                "fatigue": False,
            },
        },
        "odds": {
            "Фонбет": [1.56, 2.38],
            "Винлайн": [1.62, 2.28],
            "Бетбум": [1.58, 2.32],
            "Лига Ставок": [1.54, 2.35],
        },
        "pinnacle_open": [1.65, 2.25],
        "pinnacle_current": [1.62, 2.30],
        "lineups_confirmed": True,
        "suspicious_tournament": False,
        "bankroll_stage": "calibration",
    }


class TestEffectiveElo(unittest.TestCase):
    def test_weak_link_penalty_exact_formula(self):
        # 4x3000 + 1x2200 -> avg=2840, min=2200, diff=640, excess=390 -> penalty=97.5 -> eff=2742.5
        pa = _make_players([3000, 3000, 3000, 3000, 2200])
        pb = _make_players([2900, 2900, 2900, 2900, 2900])
        info_a, info_b, delta = compute_effective_elo_pair(pa, pb, "BO3")
        self.assertAlmostEqual(info_a["elo_avg"], 2840.0, places=2)
        self.assertAlmostEqual(info_a["weak_link_penalty"], 97.5, places=2)
        self.assertAlmostEqual(info_a["elo_eff"], 2742.5, places=2)
        self.assertAlmostEqual(info_b["weak_link_penalty"], 0.0, places=2)
        self.assertAlmostEqual(delta, 2742.5 - 2900.0, places=2)

    def test_star_bonus_bo1_vs_bo3(self):
        # Звезда 3300 против среднего соперника 2800 (+500 >= 300 и >= 3200)
        pa = _make_players([3300, 2900, 2900, 2900, 2900])
        pb = _make_players([2800, 2800, 2800, 2800, 2800])

        info_a_bo1, info_b_bo1, _ = compute_effective_elo_pair(pa, pb, "BO1")
        self.assertEqual(info_a_bo1["star_bonus"], 30.0)
        self.assertEqual(info_b_bo1["star_bonus"], 0.0)

        info_a_bo3, _, _ = compute_effective_elo_pair(pa, pb, "BO3")
        self.assertEqual(info_a_bo3["star_bonus"], 15.0)
        self.assertAlmostEqual(info_a_bo1["elo_eff"] - info_a_bo3["elo_eff"], 15.0, places=2)

    def test_star_bonus_not_applied_below_thresholds(self):
        # Игрок 3150 (< 3200) не получает бонус даже при +350 к сопернику
        pa = _make_players([3150, 2900, 2900, 2900, 2900])
        pb = _make_players([2800, 2800, 2800, 2800, 2800])
        info_a, _, _ = compute_effective_elo_pair(pa, pb, "BO1")
        self.assertEqual(info_a["star_bonus"], 0.0)

        # Игрок 3250, но соперник 3000 (+250 < 300) -> без бонуса
        pa2 = _make_players([3250, 3000, 3000, 3000, 3000])
        pb2 = _make_players([3000, 3000, 3000, 3000, 3000])
        info_a2, _, _ = compute_effective_elo_pair(pa2, pb2, "BO1")
        self.assertEqual(info_a2["star_bonus"], 0.0)

    def test_bench_players_ignored(self):
        pa = _make_players([3000, 3000, 3000, 3000, 3000])
        pa.append({"nick": "bench_low", "elo": 1500, "verified": False, "bench": True, "stale_days": 200})
        pb = _make_players([3000, 3000, 3000, 3000, 3000])
        info_a, _, _ = compute_effective_elo_pair(pa, pb, "BO3")
        self.assertEqual(info_a["elo_avg"], 3000.0)
        self.assertEqual(info_a["weak_link_penalty"], 0.0)
        self.assertEqual(info_a["unreliable_count"], 0)


class TestHltvAndContextAdjustments(unittest.TestCase):
    def test_hltv_rating_and_cap(self):
        ta = {"players": [], "hltv": {"avg_rating": 1.12}}
        tb = {"players": [], "hltv": {"avg_rating": 1.02}}
        adj = compute_hltv_adjustments(ta, tb)
        # +0.10 -> +80 Elo
        self.assertAlmostEqual(adj["rating_elo"], 80.0, places=2)

        # Проверка потолка при экстремальном разрыве
        ta_ext = {"players": [], "hltv": {"avg_rating": 1.40}}
        tb_ext = {"players": [], "hltv": {"avg_rating": 0.85}}
        adj_ext = compute_hltv_adjustments(ta_ext, tb_ext)
        self.assertEqual(adj_ext["rating_elo"], 160.0)

    def test_hltv_rank_logarithmic_scale(self):
        # Топ-30 против топ-120 даёт весомый вклад, а #110 vs #130 — небольшой
        adj_wide = compute_hltv_adjustments(
            {"players": [], "hltv": {"rank": 30}},
            {"players": [], "hltv": {"rank": 120}},
        )
        adj_close = compute_hltv_adjustments(
            {"players": [], "hltv": {"rank": 110}},
            {"players": [], "hltv": {"rank": 130}},
        )
        self.assertGreater(adj_wide["rank_elo"], 50.0)
        self.assertGreater(adj_close["rank_elo"], 0.0)
        self.assertLess(adj_close["rank_elo"], 15.0)
        self.assertGreater(adj_wide["rank_elo"], adj_close["rank_elo"] * 5)

    def test_hltv_recent_form(self):
        adj = compute_hltv_adjustments(
            {"players": [], "hltv": {"recent_form": ["W", "W", "W", "W", "W"]}},
            {"players": [], "hltv": {"recent_form": ["L", "L", "L", "L", "L"]}},
        )
        self.assertGreater(adj["form_elo"], 70.0)
        self.assertLessEqual(adj["form_elo"], 90.0)

        adj_even = compute_hltv_adjustments(
            {"players": [], "hltv": {"recent_form": ["W", "L", "W", "L"]}},
            {"players": [], "hltv": {"recent_form": ["L", "W", "L", "W"]}},
        )
        self.assertEqual(adj_even["form_elo"], 0.0)

    def test_mappool_hltv_priority_and_faceit_fallback(self):
        # Team A имеет HLTV mirage (played >= 4 -> приоритет HLTV 75%), несмотря на плохой FACEIT 40%
        # Team B не имеет HLTV карт, работает фоллбек на FACEIT (mirage 35%)
        ta = {
            "players": _make_players(
                [3000] * 5,
                faceit_maps={"mirage": {"matches": 40, "winrate": 40.0}},
            ),
            "hltv": {
                "maps": {"mirage": {"played": 10, "winrate": 75.0}},
            },
        }
        tb = {
            "players": _make_players(
                [3000] * 5,
                faceit_maps={"mirage": {"matches": 30, "winrate": 0.35}},
            ),
            "hltv": {},
        }
        adj = compute_hltv_adjustments(ta, tb, expected_maps=["de_mirage"])
        self.assertEqual(adj["maps_resolved_a"]["mirage"]["source"], "hltv")
        self.assertEqual(adj["maps_resolved_b"]["mirage"]["source"], "faceit")
        self.assertGreater(adj["mappool_elo"], 50.0)
        self.assertIn("mirage", adj["per_map_elo"])

        # Без expected_maps используется overall_pool
        adj_overall = compute_hltv_adjustments(ta, tb, expected_maps=[])
        self.assertEqual(adj_overall["mappool_mode"], "overall_pool")
        self.assertGreater(adj_overall["mappool_elo"], 30.0)

    def test_context_adjustments_exact_values(self):
        m = _base_match()
        m["team_a"]["hltv"]["standin_info"] = "igl_or_awp"  # -120
        m["team_b"]["hltv"]["standin_info"] = "rifle"       # -60 -> net -60
        m["team_a"]["hltv"]["matches_together"] = 5         # -70
        m["team_b"]["hltv"]["matches_together"] = 30        # 0 -> net -70
        m["team_a"]["context"]["ping_advantage"] = -1
        m["team_b"]["context"]["ping_advantage"] = 1        # net -75 (не -150!)
        m["team_a"]["context"]["motivation"] = "low"        # -60
        m["team_a"]["context"]["fatigue"] = True            # -50

        res = analyze_match(m)
        ctx = res["adjustments"]["context"]
        self.assertEqual(ctx["standin_elo"], -60.0)
        self.assertEqual(ctx["synergy_elo"], -70.0)
        self.assertEqual(ctx["ping_elo"], -75.0)
        self.assertEqual(ctx["motivation_elo"], -60.0)
        self.assertEqual(ctx["fatigue_elo"], -50.0)
        self.assertEqual(ctx["total"], -315.0)


class TestProbabilitiesAndMarkets(unittest.TestCase):
    def test_map_prob_formula_and_cap(self):
        self.assertAlmostEqual(map_win_prob(0.0), 0.5, places=6)
        expected_200 = 1.0 / (1.0 + 10.0 ** (-200.0 / 500.0))
        self.assertAlmostEqual(map_win_prob(200.0), expected_200, places=6)
        # Потолок 0.83
        self.assertAlmostEqual(map_win_prob(2000.0), 0.83, places=6)
        self.assertAlmostEqual(map_win_prob(-2000.0), 0.17, places=6)

    def test_bo3_smoothed_vs_three_maps_and_bo1(self):
        bo1 = compute_match_probabilities(200.0, 0.0, "BO1")
        bo3_smooth = compute_match_probabilities(200.0, 0.0, "BO3")
        # В BO3 фаворит сильнее, чем в BO1
        self.assertGreater(bo3_smooth["prob_a"], bo1["prob_a"])
        self.assertEqual(bo3_smooth["mode"], "bo3_smoothed")

        # Проверка точной формулы сглаженного BO3
        pm = map_win_prob(200.0)
        p_raw = (pm ** 2) * (3.0 - 2.0 * pm)
        self.assertAlmostEqual(bo3_smooth["prob_a"], 0.85 * p_raw + 0.15 * pm, places=4)

        # Проверка BO3 по 3 конкретным картам
        per_map = {"mirage": 120.0, "ancient": -80.0, "nuke": 60.0}
        bo3_maps = compute_match_probabilities(
            100.0,
            sum(per_map.values()) / 3.0,
            "BO3",
            expected_maps=["mirage", "ancient", "nuke"],
            per_map_elo=per_map,
        )
        self.assertEqual(bo3_maps["mode"], "bo3_three_maps")
        p1 = map_win_prob(220.0)
        p2 = map_win_prob(20.0)
        p3 = map_win_prob(160.0)
        expected_3m = p1 * p2 + p1 * (1 - p2) * p3 + (1 - p1) * p2 * p3
        self.assertAlmostEqual(bo3_maps["prob_a"], expected_3m, places=4)
        self.assertAlmostEqual(bo3_maps["fair_odds_a"], 1.0 / expected_3m, places=3)

    def test_best_bookmaker_selection_and_margin(self):
        m = _base_match()
        res = analyze_match(m)
        self.assertEqual(res["market"]["best_a"]["bookmaker"], "Винлайн")
        self.assertEqual(res["market"]["best_a"]["odds"], 1.62)
        self.assertEqual(res["market"]["best_b"]["bookmaker"], "Фонбет")
        self.assertEqual(res["market"]["best_b"]["odds"], 2.38)

        # Проверка маржи Фонбет: 1/1.56 + 1/2.38 - 1
        expected_margin = round(((1.0 / 1.56) + (1.0 / 2.38) - 1.0) * 100.0, 2)
        self.assertEqual(res["market"]["by_bookmaker"]["Фонбет"]["margin_pct"], expected_margin)

        # Выбор лучшего кандидата — Team A в Винлайне
        self.assertEqual(res["recommendation"]["pick_side"], "A")
        self.assertEqual(res["recommendation"]["bookmaker"], "Винлайн")


class TestSkepticFilterAndStakes(unittest.TestCase):
    def test_clean_bo3_bet_and_calibration_stake(self):
        m = _base_match()
        # Подогреем кэф слегка, чтобы EV >= 10% (но <= 22%) для проверки 1.5% ставки в calibration
        res = analyze_match(m)
        p_a = res["probabilities"]["prob_a"]
        target_odds = round(1.12 / p_a, 2)  # EV = +12%
        m["odds"]["Винлайн"] = [target_odds, 2.35]
        res = analyze_match(m)

        self.assertEqual(res["recommendation"]["verdict"], "BET")
        self.assertEqual(len(res["skeptic"]["red_flags"]), 0)
        self.assertEqual(len(res["skeptic"]["yellow_flags"]), 0)
        self.assertEqual(res["recommendation"]["stake_pct"], 1.5)

        # При EV 7% (< 10%) в calibration ставка = 1.0%
        m["odds"]["Винлайн"] = [round(1.07 / p_a, 2), 2.35]
        m["odds"]["Фонбет"] = [1.20, 2.35]
        m["odds"]["Бетбум"] = [1.20, 2.35]
        m["odds"]["Лига Ставок"] = [1.20, 2.35]
        res2 = analyze_match(m)
        self.assertEqual(res2["recommendation"]["verdict"], "BET")
        self.assertEqual(res2["recommendation"]["stake_pct"], 1.0)

    def test_kelly_stake_and_cap(self):
        m = _base_match()
        m["bankroll_stage"] = "kelly"
        res0 = analyze_match(m)
        p_a = res0["probabilities"]["prob_a"]

        # Умеренный EV +8% -> Kelly ниже потолка 3%
        k_mod = round(1.08 / p_a, 3)
        m["odds"] = {"Винлайн": [k_mod, 2.80]}
        res_mod = analyze_match(m)
        self.assertEqual(res_mod["recommendation"]["verdict"], "BET")
        expected_kelly = round(min(3.0, 0.25 * ((p_a * k_mod - 1.0) / (k_mod - 1.0)) * 100.0), 2)
        self.assertAlmostEqual(res_mod["recommendation"]["stake_pct"], expected_kelly, places=1)
        self.assertLessEqual(res_mod["recommendation"]["stake_pct"], 3.0)

        # Высокий EV +20% при невысоком кэфе -> упирается в потолок 3.0%
        k_high = round(1.20 / p_a, 3)
        m["odds"] = {"Винлайн": [k_high, 2.80]}
        res_high = analyze_match(m)
        self.assertEqual(res_high["recommendation"]["stake_pct"], 3.0)

    def test_red_flag_pinnacle_drop_against_us_and_any_20pct(self):
        m = _base_match()
        res0 = analyze_match(m)
        k_good = round(1.12 / res0["probabilities"]["prob_a"], 2)
        m["odds"] = {"Винлайн": [k_good, 2.40]}

        # 1) Падение кэфа соперника (против нас) на 16% (>= 15%) -> SKIP
        m["pinnacle_open"] = [1.60, 2.50]
        m["pinnacle_current"] = [1.80, 2.10]  # drop_b = 16.0%
        res1 = analyze_match(m)
        self.assertEqual(res1["recommendation"]["verdict"], "SKIP")
        self.assertTrue(any("Pinnacle" in f for f in res1["skeptic"]["red_flags"]))

        # 2) Падение кэфа на нашу же сторону на 22% (>= 20% вообще) -> SKIP
        m["pinnacle_open"] = [2.00, 1.90]
        m["pinnacle_current"] = [1.56, 2.40]  # drop_a = 22.0%
        res2 = analyze_match(m)
        self.assertEqual(res2["recommendation"]["verdict"], "SKIP")
        self.assertTrue(any("20%" in f or "Аномальный прогруз" in f for f in res2["skeptic"]["red_flags"]))

    def test_red_flags_tournament_lineups_standin_faceit_odds_ev_motivation(self):
        base = _base_match()
        p_a = analyze_match(base)["probabilities"]["prob_a"]
        base["odds"] = {"Винлайн": [round(1.12 / p_a, 2), 2.40]}

        # suspicious_tournament
        m = copy.deepcopy(base)
        m["suspicious_tournament"] = True
        r = analyze_match(m)
        self.assertEqual(r["recommendation"]["verdict"], "SKIP")
        self.assertTrue(any("турнир" in f.lower() for f in r["skeptic"]["red_flags"]))

        # lineups_confirmed = False
        m = copy.deepcopy(base)
        m["lineups_confirmed"] = False
        r = analyze_match(m)
        self.assertEqual(r["recommendation"]["verdict"], "SKIP")
        self.assertTrue(any("подтвержд" in f.lower() for f in r["skeptic"]["red_flags"]))

        # unknown stand-in
        m = copy.deepcopy(base)
        m["team_b"]["hltv"]["standin_info"] = "unknown"
        r = analyze_match(m)
        self.assertEqual(r["recommendation"]["verdict"], "SKIP")
        self.assertTrue(any("стендин" in f.lower() for f in r["skeptic"]["red_flags"]))

        # 2+ missing FACEIT
        m = copy.deepcopy(base)
        m["team_a"]["players"][0]["elo"] = None
        m["team_a"]["players"][1]["verified"] = False
        r = analyze_match(m)
        self.assertEqual(r["recommendation"]["verdict"], "SKIP")
        self.assertTrue(any("FACEIT" in f for f in r["skeptic"]["red_flags"]))

        # 2+ stale_days > 90
        m = copy.deepcopy(base)
        m["team_a"]["players"][0]["stale_days"] = 95
        m["team_b"]["players"][0]["stale_days"] = 120
        r = analyze_match(m)
        self.assertEqual(r["recommendation"]["verdict"], "SKIP")
        self.assertTrue(any("FACEIT" in f for f in r["skeptic"]["red_flags"]))

        # Bad odds < 1.30
        m = copy.deepcopy(base)
        m["odds"] = {"Винлайн": [1.25, 3.80]}
        r = analyze_match(m)
        self.assertEqual(r["recommendation"]["verdict"], "SKIP")
        self.assertTrue(any("диапазон" in f.lower() for f in r["skeptic"]["red_flags"]))

        # Bad odds > 3.50 (выбирается B с кэфом 4.20)
        m = copy.deepcopy(base)
        m["odds"] = {"Винлайн": [1.10, 4.20]}
        r = analyze_match(m)
        self.assertEqual(r["recommendation"]["verdict"], "SKIP")
        self.assertTrue(any("диапазон" in f.lower() for f in r["skeptic"]["red_flags"]))

        # Low EV: < 5% BO3
        m = copy.deepcopy(base)
        m["odds"] = {"Винлайн": [round(1.03 / p_a, 2), 2.10]}
        r = analyze_match(m)
        self.assertEqual(r["recommendation"]["verdict"], "SKIP")
        self.assertTrue(any("EV" in f for f in r["skeptic"]["red_flags"]))

        # Low EV: BO1 требует >= 8% (при 6.5% -> SKIP)
        m = copy.deepcopy(base)
        m["format"] = "BO1"
        m["expected_maps"] = ["mirage"]
        p_bo1 = analyze_match(m)["probabilities"]["prob_a"]
        m["odds"] = {"Винлайн": [round(1.065 / p_bo1, 2), 2.10]}
        r = analyze_match(m)
        self.assertEqual(r["recommendation"]["verdict"], "SKIP")
        self.assertTrue(any("BO1" in f for f in r["skeptic"]["red_flags"]))

        # Low motivation on our chosen team
        m = copy.deepcopy(base)
        m["team_a"]["context"]["motivation"] = "low"
        p_low_mot = analyze_match(m)["probabilities"]["prob_a"]
        m["odds"] = {"Винлайн": [round(1.12 / p_low_mot, 2), 2.10]}
        r = analyze_match(m)
        self.assertEqual(r["recommendation"]["verdict"], "SKIP")
        self.assertTrue(any("мотивац" in f.lower() for f in r["skeptic"]["red_flags"]))

    def test_ev_over_22_anomaly_alarm(self):
        m = _base_match()
        p_a = analyze_match(m)["probabilities"]["prob_a"]
        # EV ~ +26% -> флаг тревоги (жёлтый, режет ставку вдвое)
        m["odds"] = {"Винлайн": [round(1.26 / p_a, 2), 2.20]}
        r = analyze_match(m)
        self.assertTrue(r["skeptic"]["ev_anomaly"])
        self.assertEqual(r["recommendation"]["verdict"], "HALF_BET")
        self.assertTrue(any("разрыв с рынком" in f for f in r["skeptic"]["yellow_flags"]))
        self.assertEqual(r["recommendation"]["stake_pct"], 0.5)

        # EV ~ +40% -> красный флаг и SKIP
        m["odds"] = {"Винлайн": [round(1.40 / p_a, 2), 2.20]}
        r2 = analyze_match(m)
        self.assertTrue(r2["skeptic"]["ev_anomaly"])
        self.assertEqual(r2["recommendation"]["verdict"], "SKIP")
        self.assertTrue(any("разрыв с рынком" in f for f in r2["skeptic"]["red_flags"]))

    def test_wait_veto_for_close_bo1_without_maps(self):
        m = _base_match()
        m["format"] = "BO1"
        m["expected_maps"] = []
        # Делаем команды близкими по силе (|delta_total| < 250)
        m["team_a"]["players"] = _make_players([2950, 2940, 2930, 2920, 2910])
        m["team_b"]["players"] = _make_players([2900, 2890, 2880, 2870, 2860])
        m["team_a"]["hltv"]["rank"] = 60
        m["team_b"]["hltv"]["rank"] = 70
        m["team_a"]["hltv"]["avg_rating"] = 1.05
        m["team_b"]["hltv"]["avg_rating"] = 1.04
        m["team_a"]["hltv"]["recent_form"] = ["W", "L", "W", "L", "W"]
        m["team_b"]["hltv"]["recent_form"] = ["W", "L", "W", "L", "L"]

        p_a = analyze_match(m)["probabilities"]["prob_a"]
        m["odds"] = {"Винлайн": [round(1.12 / p_a, 2), 2.00]}

        r_wait = analyze_match(m)
        self.assertTrue(r_wait["skeptic"]["wait_veto"])
        self.assertEqual(r_wait["recommendation"]["verdict"], "WAIT_VETO")
        self.assertEqual(r_wait["recommendation"]["stake_pct"], 0.0)

        # После объявления карты BO1 переходит в BET
        m["expected_maps"] = ["mirage"]
        p_a_map = analyze_match(m)["probabilities"]["prob_a"]
        m["odds"] = {"Винлайн": [round(1.12 / p_a_map, 2), 2.00]}
        r_bet = analyze_match(m)
        self.assertEqual(r_bet["recommendation"]["verdict"], "BET")
        self.assertEqual(r_bet["recommendation"]["stake_pct"], 1.0)

    def test_yellow_flags_halve_stake_and_two_yellows_skip(self):
        m = _base_match()
        # 1 жёлтый флаг: усталость -> HALF_BET (0.5%)
        m["team_a"]["context"]["fatigue"] = True
        p_a = analyze_match(m)["probabilities"]["prob_a"]
        m["odds"] = {"Винлайн": [round(1.12 / p_a, 2), 2.40]}
        r1 = analyze_match(m)
        self.assertEqual(len(r1["skeptic"]["yellow_flags"]), 1)
        self.assertEqual(r1["recommendation"]["verdict"], "HALF_BET")
        self.assertEqual(r1["recommendation"]["stake_pct"], 0.5)

        # 2-й жёлтый флаг: нет данных HLTV у team_b -> SKIP
        m["team_b"]["hltv"] = {}
        p_a2 = analyze_match(m)["probabilities"]["prob_a"]
        m["odds"] = {"Винлайн": [round(1.12 / p_a2, 2), 2.40]}
        r2 = analyze_match(m)
        self.assertGreaterEqual(len(r2["skeptic"]["yellow_flags"]), 2)
        self.assertEqual(r2["recommendation"]["verdict"], "SKIP")
        self.assertEqual(r2["recommendation"]["stake_pct"], 0.0)

        # Проверка жёлтого флага: свежий микс + пинг против нас -> 2 жёлтых = SKIP
        m3 = _base_match()
        m3["team_a"]["hltv"]["matches_together"] = 4
        m3["team_a"]["context"]["ping_advantage"] = -1
        p_a3 = analyze_match(m3)["probabilities"]["prob_a"]
        m3["odds"] = {"Винлайн": [round(1.12 / p_a3, 2), 2.40]}
        r3 = analyze_match(m3)
        self.assertEqual(len(r3["skeptic"]["yellow_flags"]), 2)
        self.assertEqual(r3["recommendation"]["verdict"], "SKIP")

    def test_recommendation_card_formatting(self):
        m = _base_match()
        p_a = analyze_match(m)["probabilities"]["prob_a"]
        m["odds"] = {
            "Винлайн": [round(1.12 / p_a, 2), 2.35],
            "Фонбет": [1.50, 2.38],
        }
        res = analyze_match(m)
        card = format_recommendation_card(res)
        self.assertIn("Alpha Squad vs Beta Mix", card)
        self.assertIn("🟢 СТАВКА", card)
        self.assertIn("Статистика HLTV", card)
        self.assertIn("ранг #55", card)
        self.assertIn("Винлайн", card)
        self.assertIn("ПРОВЕРКА СКЕПТИКА", card)

        # Проверка рендера HALF_BET, WAIT_VETO и SKIP
        m_half = copy.deepcopy(m)
        m_half["team_a"]["context"]["fatigue"] = True
        p_h = analyze_match(m_half)["probabilities"]["prob_a"]
        m_half["odds"] = {"Винлайн": [round(1.12 / p_h, 2), 2.35]}
        self.assertIn("0.5 СТАВКИ", format_recommendation_card(analyze_match(m_half)))

        m_wait = copy.deepcopy(m)
        m_wait["format"] = "BO1"
        m_wait["expected_maps"] = []
        p_w = analyze_match(m_wait)["probabilities"]["prob_a"]
        m_wait["odds"] = {"Винлайн": [round(1.12 / p_w, 2), 2.10]}
        self.assertIn("ЖДАТЬ ВЕТО", format_recommendation_card(analyze_match(m_wait)))

        m_skip = copy.deepcopy(m)
        m_skip["suspicious_tournament"] = True
        self.assertIn("ПРОПУСК", format_recommendation_card(analyze_match(m_skip)))


class TestJournalLifecycle(unittest.TestCase):
    def test_full_lifecycle_append_settle_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            jpath = os.path.join(tmp, "bets_journal.csv")

            # 1) Чистая ставка -> WIN (stake 1.5%, odds 1.80, close 1.65)
            m1 = _base_match()
            p1 = analyze_match(m1)["probabilities"]["prob_a"]
            m1["odds"] = {"Винлайн": [round(1.12 / p1, 2), 2.40]}
            res1 = analyze_match(m1)
            # Зафиксируем удобный кэф для точной проверки цифр
            res1["recommendation"]["odds"] = 1.80
            res1["recommendation"]["stake_pct"] = 1.50
            e1 = append_entry(res1, path=jpath, note="хороший маппул")

            # 2) Вторая ставка -> LOSS (stake 1.0%, odds 2.00, close 2.10)
            res2 = copy.deepcopy(res1)
            res2["recommendation"]["odds"] = 2.00
            res2["recommendation"]["stake_pct"] = 1.00
            e2 = append_entry(res2, path=jpath)

            # 3) Третья ставка -> VOID (stake 1.0%, odds 1.75, close 1.75)
            res3 = copy.deepcopy(res1)
            res3["recommendation"]["odds"] = 1.75
            res3["recommendation"]["stake_pct"] = 1.00
            e3 = append_entry(res3, path=jpath)

            # 4) Пропуск -> LOSS (проверка аудита пропусков, pnl=0)
            m_skip = _base_match()
            m_skip["suspicious_tournament"] = True
            res_skip = analyze_match(m_skip)
            e_skip = append_entry(res_skip, path=jpath, note="скип по 322")

            # Проверяем формат файла (UTF-8 BOM и разделитель ';')
            with open(jpath, "rb") as fh:
                raw = fh.read()
            self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
            self.assertIn(b";", raw)

            loaded = load_entries(jpath)
            self.assertEqual(len(loaded), 4)
            self.assertEqual(len({e["id"] for e in loaded}), 4)

            # Фиксируем исходы
            s1 = settle_entry(e1["id"], "WIN", closing_odds=1.65, path=jpath)
            self.assertAlmostEqual(s1["pnl_pct"], 1.50 * 0.80, places=4)  # +1.20%
            expected_clv1 = round((1.80 / 1.65 - 1.0) * 100.0, 2)
            self.assertEqual(s1["clv_pct"], expected_clv1)

            s2 = settle_entry(e2["id"], "LOSS", closing_odds=2.10, path=jpath)
            self.assertAlmostEqual(s2["pnl_pct"], -1.00, places=4)
            expected_clv2 = round((2.00 / 2.10 - 1.0) * 100.0, 2)
            self.assertEqual(s2["clv_pct"], expected_clv2)

            s3 = settle_entry(e3["id"], "VOID", closing_odds=1.75, path=jpath)
            self.assertEqual(s3["pnl_pct"], 0.0)
            self.assertEqual(s3["clv_pct"], 0.0)

            s_skip = settle_entry(e_skip["id"], "LOSS", path=jpath)
            self.assertEqual(s_skip["pnl_pct"], 0.0)

            # Сводка
            summary = compute_summary(jpath)
            self.assertEqual(summary["total_entries"], 4)
            self.assertEqual(summary["total_bets"], 3)
            self.assertEqual(summary["total_skips"], 1)
            self.assertEqual(summary["settled_bets"], 3)
            self.assertEqual(summary["pending_bets"], 0)
            self.assertEqual(summary["wins"], 1)
            self.assertEqual(summary["losses"], 1)
            self.assertEqual(summary["voids"], 1)
            self.assertEqual(summary["winrate_pct"], 50.0)
            self.assertAlmostEqual(summary["total_pnl_pct"], 0.20, places=4)
            self.assertAlmostEqual(summary["total_staked_pct"], 2.50, places=4)
            self.assertAlmostEqual(summary["roi_pct"], round(0.20 / 2.50 * 100.0, 2), places=2)
            expected_avg_clv = round((expected_clv1 + expected_clv2 + 0.0) / 3.0, 2)
            self.assertEqual(summary["avg_clv_pct"], expected_avg_clv)
            self.assertEqual(summary["skip_losses"], 1)

    def test_journal_errors_and_env_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            jpath = os.path.join(tmp, "j.csv")
            self.assertEqual(load_entries(jpath), [])
            empty_summary = compute_summary(jpath)
            self.assertEqual(empty_summary["total_entries"], 0)
            self.assertIsNone(empty_summary["winrate_pct"])

            with self.assertRaises(ValueError):
                settle_entry("any-id", "INVALID", path=jpath)
            with self.assertRaises(KeyError):
                settle_entry("missing-id", "WIN", path=jpath)

            old_env = os.environ.get("CS_ELO_RESULTS")
            try:
                os.environ["CS_ELO_RESULTS"] = tmp
                self.assertEqual(default_journal_path(), os.path.join(tmp, "bets_journal.csv"))
            finally:
                if old_env is None:
                    os.environ.pop("CS_ELO_RESULTS", None)
                else:
                    os.environ["CS_ELO_RESULTS"] = old_env


class TestContractRegressions(unittest.TestCase):
    def test_context_standin_and_matches_together_not_shadowed_by_hltv_defaults(self):
        # Имитирует структуру из hltv_data.normalize_hltv_dict (где standin_info='none' всегда есть)
        m = _base_match()
        m["team_a"]["hltv"]["standin_info"] = "none"
        m["team_a"]["context"]["standin_info"] = "igl_or_awp"
        m["team_a"]["hltv"]["matches_together"] = ""
        m["team_a"]["context"]["matches_together"] = 4

        res = analyze_match(m)
        self.assertEqual(res["adjustments"]["context"]["standin_elo"], -120.0)
        self.assertEqual(res["adjustments"]["context"]["synergy_elo"], -70.0)
        self.assertEqual(res["team_a"]["hltv"]["standin_info"], "igl_or_awp")
        self.assertEqual(res["team_a"]["hltv"]["matches_together"], 4)

        # unknown в context при hltv.standin_info == 'none' должен давать красный флаг
        m2 = _base_match()
        m2["team_b"]["hltv"]["standin_info"] = "none"
        m2["team_b"]["context"]["standin_info"] = "unknown"
        res2 = analyze_match(m2)
        self.assertEqual(res2["recommendation"]["verdict"], "SKIP")
        self.assertTrue(any("стендин" in f.lower() for f in res2["skeptic"]["red_flags"]))

    def test_map_name_aliases_dust2_and_cbble(self):
        ta = {
            "players": [],
            "hltv": {"maps": {"dust2": {"played": 10, "winrate": 0.75}, "cobblestone": {"played": 8, "winrate": 0.70}}},
        }
        tb = {
            "players": [],
            "hltv": {"maps": {"d2": {"played": 10, "winrate": 0.30}, "cbble": {"played": 8, "winrate": 0.35}}},
        }
        adj = compute_hltv_adjustments(ta, tb, expected_maps=["Dust 2", "Dust II", "de_cbble"])
        self.assertIn("dust2", adj["per_map_elo"])
        self.assertIn("cobblestone", adj["per_map_elo"])
        self.assertGreater(adj["per_map_elo"]["dust2"], 60.0)
        self.assertGreater(adj["per_map_elo"]["cobblestone"], 40.0)

    def test_unverified_excluded_and_faceit_nested_fallbacks(self):
        # Неподтверждённый игрок с 100% винрейтом не должен искажать маппул;
        # поддерживаются cs2_stats.maps, activity.stale_days и played=None -> matches
        players_a = [
            {
                "nick": "ok1",
                "elo": 3000,
                "verified": True,
                "activity": {"stale_days": 100},
                "cs2_stats": {"maps": {"Dust 2": {"played": None, "matches": 20, "winrate": "65%"}}},
            },
            {
                "nick": "ok2",
                "elo": 3000,
                "verified": True,
                "activity": {"stale_days": 110},
                "cs2_stats": {"maps": {"dust2": {"matches": 20, "winrate": 0.65}}},
            },
            {
                "nick": "unver",
                "elo": 3500,
                "verified": False,
                "faceit_maps": {"dust2": {"matches": 100, "winrate": 1.0}},
            },
            {"nick": "ok3", "elo": 3000, "verified": True},
            {"nick": "ok4", "elo": 3000, "verified": True},
            None,  # некорректный элемент не должен ронять расчёт
            "broken_entry",
        ]
        m = _base_match()
        m["team_a"]["players"] = players_a
        m["team_a"]["hltv"] = {}
        m["team_b"]["hltv"] = {}
        m["expected_maps"] = ["Dust 2"]

        res = analyze_match(m)
        # 2 игрока с activity.stale_days > 90 + 1 unverified -> красный флаг FACEIT
        self.assertEqual(res["team_a"]["stale_90_count"], 2)
        self.assertEqual(res["recommendation"]["verdict"], "SKIP")
        self.assertTrue(any("FACEIT" in f for f in res["skeptic"]["red_flags"]))
        # Маппул Team A по dust2 == 0.65 (не искажён unverified игроком с 1.0)
        self.assertAlmostEqual(res["team_a"]["hltv"]["maps"]["dust2"]["winrate"], 0.65, places=4)

    def test_winrate_edge_values_and_low_sample_hltv_card_line(self):
        from app.betting_model import _norm_winrate

        self.assertIsNone(_norm_winrate(True))
        self.assertIsNone(_norm_winrate(False))
        self.assertIsNone(_norm_winrate(float("nan")))
        self.assertIsNone(_norm_winrate(float("inf")))
        self.assertIsNone(_norm_winrate(float("-inf")))
        self.assertAlmostEqual(_norm_winrate("67%"), 0.67, places=4)

        # Команда с HLTV-данными только из карт с played < 4 (hltv_low_sample) не даёт пустую строку в карточке
        m = _base_match()
        m["team_a"]["hltv"] = {"maps": {"mirage": {"played": 2, "winrate": 0.75}}}
        res = analyze_match(m)
        card = format_recommendation_card(res)
        self.assertNotIn("  - Alpha Squad: \n", card)
        self.assertIn("  - Alpha Squad: лучшие карты: mirage 75%(2)", card)


class TestCalibrationAndRegionalReliability(unittest.TestCase):
    def test_ranked_vs_unranked_flyquest_vs_mix_and_both_unranked(self):
        fq_players = _make_players(
            [3962, 4077, 3452, 3143, 3408],
            faceit_maps={"mirage": {"matches": 475, "winrate": 0.62}, "dust2": {"matches": 332, "winrate": 0.65}},
        )
        mix_players = _make_players(
            [4038, 3823, 3573, 3885, 4397],
            faceit_maps={"mirage": {"matches": 884, "winrate": 0.58}, "dust2": {"matches": 408, "winrate": 0.59}},
        )
        dd_players = _make_players(
            [3018, 3216, 2564, 2912, 2578],
            faceit_maps={"mirage": {"matches": 774, "winrate": 0.53}, "dust2": {"matches": 550, "winrate": 0.53}},
        )

        # 1) FlyQuest (#30, WWWWWL) vs 6yuBoJlbl (unranked, mix 8) -> FlyQuest фаворит 60-78%
        m_fq = {
            "tournament": "eXTREMESLAND 2026",
            "format": "BO3",
            "team_a": {
                "name": "FlyQuest",
                "players": fq_players,
                "hltv": {"rank": 30, "recent_form": "WWWWWL"},
            },
            "team_b": {
                "name": "6yuBoJlbl",
                "players": mix_players,
                "hltv": {},
                "context": {"matches_together": 8},
            },
            "odds": {"Фонбет": [1.50, 2.60]},
        }
        r_fq = analyze_match(m_fq)
        self.assertTrue(r_fq["adjustments"]["hltv"]["unranked_inferred_b"])
        self.assertEqual(r_fq["adjustments"]["hltv"]["effective_rank_b"], 200)
        self.assertGreaterEqual(r_fq["adjustments"]["hltv"]["rank_elo"], 140.0)
        self.assertEqual(r_fq["adjustments"]["faceit_weight_reason"], "hltv_tier_gap")
        self.assertLess(r_fq["adjustments"]["faceit_elo_weight"], 0.6)
        self.assertGreaterEqual(r_fq["probabilities"]["prob_a"], 0.60)
        self.assertLessEqual(r_fq["probabilities"]["prob_a"], 0.78)
        self.assertIn("~#200", format_recommendation_card(r_fq))

        # Без штрафа за микс FlyQuest всё равно остаётся фаворитом (>= 60%)
        m_fq_nomix = copy.deepcopy(m_fq)
        m_fq_nomix["team_b"]["context"] = {}
        r_fq_nomix = analyze_match(m_fq_nomix)
        self.assertGreaterEqual(r_fq_nomix["probabilities"]["prob_a"], 0.60)
        self.assertLessEqual(r_fq_nomix["probabilities"]["prob_a"], 0.75)

        # 2) Оба unranked: 6yuBoJlbl vs Diamond Dogs -> 6yuBoJlbl уверенный фаворит 75-88%
        m_unr = {
            "tournament": "eXTREMESLAND 2026",
            "format": "BO3",
            "team_a": {"name": "6yuBoJlbl", "players": mix_players, "hltv": {}, "context": {"matches_together": 8}},
            "team_b": {"name": "Diamond Dogs", "players": dd_players, "hltv": {}},
            "odds": {"Фонбет": [1.35, 3.10]},
        }
        r_unr = analyze_match(m_unr)
        self.assertFalse(r_unr["adjustments"]["hltv"]["unranked_inferred_a"])
        self.assertFalse(r_unr["adjustments"]["hltv"]["unranked_inferred_b"])
        self.assertEqual(r_unr["adjustments"]["hltv"]["rank_elo"], 0.0)
        self.assertEqual(r_unr["adjustments"]["faceit_elo_weight"], 1.0)
        self.assertGreaterEqual(r_unr["probabilities"]["prob_a"], 0.75)
        self.assertLessEqual(r_unr["probabilities"]["prob_a"], 0.88)

        # 3) Явно отключённый HLTV-режим не подставляет ранг 200; ранг > 200 не штрафуется против unranked
        adj_dis = compute_hltv_adjustments(
            {"players": [], "hltv": {"rank": 30}},
            {"players": [], "hltv": {"disabled": True}},
        )
        self.assertEqual(adj_dis["rank_elo"], 0.0)
        self.assertFalse(adj_dis["unranked_inferred_b"])

        adj_low_rank = compute_hltv_adjustments(
            {"players": [], "hltv": {"rank": 250}},
            {"players": [], "hltv": {}},
        )
        self.assertEqual(adj_low_rank["rank_elo"], 0.0)

    def test_low_faceit_reliability_with_hltv_reduces_weight_ignores_maps_and_lifts_red_flag(self):
        tyloo_players = _make_players(
            [3219, 3075, 3051, 2448, 3206],
            faceit_maps={"mirage": {"matches": 90, "winrate": 0.85}, "inferno": {"matches": 60, "winrate": 0.82}},
        )
        stallions_players = _make_players(
            [4030, 2890, 3380, 3503, 3534],
            faceit_maps={"mirage": {"matches": 490, "winrate": 0.55}, "dust2": {"matches": 611, "winrate": 0.64}},
        )

        # 5/5 FACEIT + low_faceit_reliability=True -> вес 20%, faceit_maps TYLOO игнорируются, TYLOO фаворит
        m = {
            "tournament": "eXTREMESLAND 2026",
            "format": "BO3",
            "team_a": {
                "name": "TYLOO",
                "players": tyloo_players,
                "hltv": {"rank": 32},
                "context": {"low_faceit_reliability": True},
            },
            "team_b": {
                "name": "Stallions",
                "players": stallions_players,
                "hltv": {},
            },
            "odds": {"Фонбет": [1.70, 2.15]},
        }
        r = analyze_match(m)
        self.assertTrue(r["team_a"]["low_faceit_reliability"])
        self.assertEqual(r["adjustments"]["faceit_elo_weight"], 0.2)
        self.assertEqual(r["adjustments"]["faceit_weight_reason"], "low_faceit_reliability")
        self.assertEqual(r["team_a"]["hltv"]["maps"], {})  # faceit_maps не использованы
        self.assertGreaterEqual(r["probabilities"]["prob_a"], 0.63)
        self.assertTrue(any("5EWin/PW" in n for n in r["skeptic"]["notes"]))
        card = format_recommendation_card(r)
        self.assertIn("5EWin/PW", card)
        self.assertIn("вес 20%", card)

        # <3 игроков на FACEIT + low_faceit_reliability=True + HLTV -> вес 0%, красного флага FACEIT нет!
        m_lt3 = copy.deepcopy(m)
        m_lt3["team_a"]["players"][2]["elo"] = None
        m_lt3["team_a"]["players"][3]["elo"] = None
        m_lt3["team_a"]["players"][4]["elo"] = None
        r_lt3 = analyze_match(m_lt3)
        self.assertEqual(r_lt3["adjustments"]["faceit_elo_weight"], 0.0)
        self.assertEqual(r_lt3["adjustments"]["faceit_weight_reason"], "low_faceit_reliability_lt3")
        self.assertEqual(r_lt3["adjustments"]["delta_elo_weighted"], 0.0)
        self.assertFalse(any("FACEIT" in f for f in r_lt3["skeptic"]["red_flags"]))
        self.assertTrue(any("красный флаг по FACEIT снят" in n for n in r_lt3["skeptic"]["notes"]))
        self.assertGreaterEqual(r_lt3["probabilities"]["prob_a"], 0.70)

    def test_low_faceit_reliability_without_hltv_keeps_red_flag(self):
        mix_players = _make_players([4038, 3823, 3573, 3885, 4397])

        # Maestro: 0/5 FACEIT, low_faceit_reliability=True, БЕЗ HLTV -> красный флаг и SKIP
        m_maestro = {
            "tournament": "eXTREMESLAND 2026",
            "format": "BO3",
            "team_a": {
                "name": "Maestro",
                "players": _make_players([None, None, None, None, None], verified=False),
                "hltv": {},
                "context": {"low_faceit_reliability": True},
            },
            "team_b": {
                "name": "6yuBoJlbl",
                "players": mix_players,
                "hltv": {},
            },
            "odds": {"Фонбет": [2.20, 1.65]},
        }
        r = analyze_match(m_maestro)
        self.assertEqual(r["adjustments"]["faceit_elo_weight"], 0.0)
        self.assertEqual(r["recommendation"]["verdict"], "SKIP")
        self.assertTrue(any("FACEIT" in f and "HLTV" in f for f in r["skeptic"]["red_flags"]))

        # Nora Gaming: 3/5 FACEIT (2 отсутствуют), low_faceit_reliability=True, БЕЗ HLTV -> красный флаг и SKIP
        m_nora = copy.deepcopy(m_maestro)
        m_nora["team_a"]["name"] = "Nora Gaming"
        m_nora["team_a"]["players"] = [
            {"nick": "n1", "elo": 1236, "verified": True, "stale_days": 5},
            {"nick": "n2", "elo": 3002, "verified": True, "stale_days": 5},
            {"nick": "n3", "elo": 1248, "verified": True, "stale_days": 5},
            {"nick": "n4", "elo": None, "verified": False},
            {"nick": "n5", "elo": None, "verified": False},
        ]
        r_nora = analyze_match(m_nora)
        self.assertEqual(r_nora["recommendation"]["verdict"], "SKIP")
        self.assertTrue(any("FACEIT" in f for f in r_nora["skeptic"]["red_flags"]))

        # Если у Team A всё снято (5EWin + HLTV), но у обычного соперника Team B нет 2 игроков FACEIT -> красный флаг остаётся
        m_opp = _base_match()
        m_opp["team_a"]["context"]["low_faceit_reliability"] = True
        m_opp["team_a"]["players"][0]["elo"] = None
        m_opp["team_a"]["players"][1]["elo"] = None
        m_opp["team_b"]["players"][0]["elo"] = None
        m_opp["team_b"]["players"][1]["elo"] = None
        r_opp = analyze_match(m_opp)
        self.assertEqual(r_opp["recommendation"]["verdict"], "SKIP")
        self.assertTrue(any("FACEIT" in f for f in r_opp["skeptic"]["red_flags"]))


if __name__ == "__main__":
    unittest.main()
