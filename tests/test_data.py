"""Unit-тесты для app/cache_store.py, app/faceit_stats.py и app/hltv_data.py.

Все тесты работают полностью оффлайн (на моках, без реальных сетевых запросов).
Запуск: python3 -m unittest tests/test_data.py
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from unittest import mock

from app.cache_store import (
    CacheStore,
    TTL_FACEIT_STATS,
    TTL_VRS,
    default_cache_path,
)
from app.faceit_stats import (
    RateLimiter,
    enrich_players_faceit,
    fetch_player_activity,
    fetch_player_cs2_stats,
    normalize_map_name,
    summarize_team_faceit,
)
from app.hltv_data import (
    HltvTeamStats,
    build_research_links,
    fetch_vrs_standings,
    lookup_vrs_rank,
    normalize_hltv_dict,
    parse_hltv_text,
    parse_vrs_markdown,
)


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class TestCacheStore(unittest.TestCase):
    def test_set_get_ttl_and_clear_expired(self) -> None:
        clock = FakeClock(1000.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, ".cache", "cache.sqlite")
            with CacheStore(db_path=db_path, time_fn=clock) as cache:
                self.assertEqual(cache.stats()["backend"], "sqlite")
                self.assertTrue(cache.set("k1", {"elo": 3100}, ttl_sec=60))
                self.assertTrue(cache.set("k2", [1, 2, 3], ttl_sec=300))

                self.assertEqual(cache.get("k1"), {"elo": 3100})
                self.assertEqual(cache.get("missing", "fallback"), "fallback")

                # Перематываем время на 61 секунду: k1 истёк, k2 жив
                clock.advance(61.0)
                st_before = cache.stats()
                self.assertEqual(st_before["total"], 2)
                self.assertEqual(st_before["active"], 1)
                self.assertEqual(st_before["expired"], 1)
                self.assertGreater(st_before["db_bytes"], 0)

                removed = cache.clear_expired()
                self.assertEqual(removed, 1)
                self.assertIsNone(cache.get("k1"))
                self.assertEqual(cache.get("k2"), [1, 2, 3])

                st_after = cache.stats()
                self.assertEqual(st_after["total"], 1)
                self.assertEqual(st_after["hits"], 2)
                self.assertEqual(st_after["misses"], 2)
                self.assertEqual(st_after["sets"], 2)

    def test_persistence_across_reopen(self) -> None:
        clock = FakeClock(5000.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "persist.sqlite")
            with CacheStore(db_path=db_path, time_fn=clock) as c1:
                c1.set("player:1", {"nick": "donk", "elo": 4100}, ttl_sec=3600)

            with CacheStore(db_path=db_path, time_fn=clock) as c2:
                self.assertEqual(c2.get("player:1"), {"nick": "donk", "elo": 4100})
                self.assertTrue(c2.delete("player:1"))
                self.assertIsNone(c2.get("player:1"))

    def test_non_positive_ttl_and_unserializable(self) -> None:
        with CacheStore(db_path=":memory:") as cache:
            cache.set("k", "v", ttl_sec=100)
            self.assertFalse(cache.set("k", "v2", ttl_sec=0))
            self.assertIsNone(cache.get("k"))
            # Множество не сериализуется в JSON — не падаем
            self.assertFalse(cache.set("bad", {1, 2, 3}, ttl_sec=60))

    def test_thread_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "threaded.sqlite")
            with CacheStore(db_path=db_path) as cache:
                errors: list[Exception] = []

                def worker(tid: int) -> None:
                    try:
                        for i in range(40):
                            key = f"t{tid}:k{i % 10}"
                            cache.set(key, {"tid": tid, "i": i}, ttl_sec=120)
                            val = cache.get(key)
                            self.assertIsNotNone(val)
                            if i % 10 == 0:
                                cache.clear_expired()
                    except Exception as exc:  # pragma: no cover
                        errors.append(exc)

                threads = [threading.Thread(target=worker, args=(t,)) for t in range(8)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()

                self.assertEqual(errors, [])
                self.assertGreater(cache.stats()["active"], 0)

    def test_fallback_to_memory_on_corrupt_or_invalid_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            corrupt = os.path.join(tmp, "corrupt.sqlite")
            with open(corrupt, "wb") as f:
                f.write(b"not a valid sqlite database file!!!")

            with CacheStore(db_path=corrupt) as cache:
                self.assertEqual(cache.stats()["backend"], "memory")
                self.assertTrue(cache.set("safe", {"ok": True}, ttl_sec=60))
                self.assertEqual(cache.get("safe"), {"ok": True})

    def test_default_cache_path_env(self) -> None:
        with mock.patch.dict(os.environ, {"CS_ELO_CACHE": "/tmp/my_custom.sqlite"}, clear=False):
            self.assertEqual(default_cache_path(), "/tmp/my_custom.sqlite")
        with mock.patch.dict(
            os.environ,
            {"CS_ELO_CACHE": "", "CS_ELO_RESULTS": "/tmp/cs_elo_res"},
            clear=False,
        ):
            self.assertEqual(
                default_cache_path(),
                os.path.join("/tmp/cs_elo_res", ".cache", "cache.sqlite"),
            )


class TestFaceitStats(unittest.TestCase):
    def test_normalize_map_name(self) -> None:
        self.assertEqual(normalize_map_name("de_mirage"), "mirage")
        self.assertEqual(normalize_map_name("Dust II"), "dust2")
        self.assertEqual(normalize_map_name("de_dust2"), "dust2")
        self.assertEqual(normalize_map_name("  Ancient "), "ancient")

    def test_fetch_player_cs2_stats_parsing_cache_and_throttler(self) -> None:
        payload = {
            "player_id": "p-123",
            "game_id": "cs2",
            "lifetime": {
                "Matches": "1,250",
                "Wins": "700",
                "Win Rate %": "56",
                "Average K/D Ratio": "1.24",
            },
            "segments": [
                {
                    "label": "Mirage",
                    "type": "Map",
                    "mode": "5v5",
                    "stats": {"Matches": "200", "Win Rate %": "60"},
                },
                {
                    "label": "de_mirage",
                    "type": "Map",
                    "mode": "5v5",
                    "stats": {"Matches": "100", "Win Rate %": "54"},
                },
                {
                    "label": "Dust II",
                    "type": "Map",
                    "mode": "5v5",
                    "stats": {"Matches": "80", "Wins": "52"},
                },
                {
                    "label": "Inferno",
                    "type": "Map",
                    "mode": "Wingman 2v2",
                    "stats": {"Matches": "50", "Win Rate %": "90"},
                },
            ],
        }
        calls: list[str] = []

        def fake_get(url: str, headers=None, timeout=20):
            calls.append(url)
            self.assertEqual(headers["Authorization"], "Bearer test-key")
            return 200, json.dumps(payload)

        limiter = mock.Mock(spec=RateLimiter)
        with CacheStore(db_path=":memory:") as cache:
            res = fetch_player_cs2_stats(
                "p-123",
                "test-key",
                cache=cache,
                throttler=limiter,
                http_get_fn=fake_get,
            )
            self.assertIsNotNone(res)
            self.assertEqual(res["matches"], 1250)
            self.assertAlmostEqual(res["winrate"], 0.56)
            self.assertAlmostEqual(res["kd"], 1.24)
            # Mirage объединён: (200*0.60 + 100*0.54) / 300 = 0.58
            self.assertEqual(res["maps"]["mirage"]["matches"], 300)
            self.assertAlmostEqual(res["maps"]["mirage"]["winrate"], 0.58)
            # Dust II нормализован -> dust2, винрейт посчитан из Wins/Matches = 52/80 = 0.65
            self.assertEqual(res["maps"]["dust2"]["matches"], 80)
            self.assertAlmostEqual(res["maps"]["dust2"]["winrate"], 0.65)
            # Wingman отфильтрован
            self.assertNotIn("inferno", res["maps"])
            self.assertEqual(limiter.wait.call_count, 1)

            # Повторный вызов берёт из кэша без HTTP и без троттлера
            res2 = fetch_player_cs2_stats(
                "p-123",
                "test-key",
                cache=cache,
                throttler=limiter,
                http_get_fn=fake_get,
            )
            self.assertEqual(res2, res)
            self.assertEqual(len(calls), 1)
            self.assertEqual(limiter.wait.call_count, 1)

    def test_retries_on_429_and_5xx_and_no_retry_on_404(self) -> None:
        responses = [
            (429, "rate limit"),
            (503, "unavailable"),
            (200, json.dumps({"lifetime": {"Matches": "10", "Win Rate %": "50", "K/D Ratio": "1.05"}, "segments": []})),
        ]
        slept: list[float] = []

        def fake_get(url: str, headers=None, timeout=20):
            return responses.pop(0)

        limiter = mock.Mock(spec=RateLimiter)
        res = fetch_player_cs2_stats(
            "p-retry",
            "k",
            throttler=limiter,
            http_get_fn=fake_get,
            sleep_fn=slept.append,
        )
        self.assertIsNotNone(res)
        self.assertEqual(res["matches"], 10)
        self.assertEqual(len(slept), 2)
        self.assertEqual(limiter.wait.call_count, 3)

        # 404 — без повторов
        calls_404 = []

        def fake_404(url: str, headers=None, timeout=20):
            calls_404.append(url)
            return 404, "not found"

        res_404 = fetch_player_cs2_stats(
            "p-missing",
            "k",
            throttler=RateLimiter(min_interval=0.0),
            http_get_fn=fake_404,
            sleep_fn=lambda _: None,
        )
        self.assertIsNone(res_404)
        self.assertEqual(len(calls_404), 1)

        # Без API-ключа — сразу None
        self.assertIsNone(fetch_player_cs2_stats("p-1", "", http_get_fn=fake_404))

    def test_fetch_player_activity_metrics_and_cache_stale_update(self) -> None:
        now = 1_750_000_000
        pid = "player-uuid-1"

        def make_match(days_ago: float, won: bool, status: str = "finished") -> dict:
            ts = int(now - days_ago * 86400)
            winner = "faction1" if won else "faction2"
            return {
                "match_id": f"m-{days_ago}",
                "started_at": ts - 2400,
                "finished_at": ts,
                "status": status,
                "teams": {
                    "faction1": {"players": [{"player_id": pid, "nickname": "star"}]},
                    "faction2": {"players": [{"player_id": "enemy-1", "nickname": "opp"}]},
                },
                "results": {"winner": winner},
            }

        history_payload = {
            "items": [
                make_match(3.0, True),
                make_match(8.0, True),
                make_match(15.0, False),
                make_match(25.0, True),
                make_match(45.0, False),
                # Отменённый матч не должен портить recent_winrate
                make_match(5.0, False, status="cancelled"),
            ]
        }
        calls = 0

        def fake_get(url: str, headers=None, timeout=20):
            nonlocal calls
            calls += 1
            self.assertIn("limit=20", url)
            return 200, json.dumps(history_payload)

        with CacheStore(db_path=":memory:") as cache:
            act = fetch_player_activity(
                pid,
                "api-key",
                cache=cache,
                now_ts=now,
                throttler=RateLimiter(min_interval=0.0),
                http_get_fn=fake_get,
            )
            self.assertIsNotNone(act)
            self.assertEqual(act["last_match_ts"], int(now - 3.0 * 86400))
            self.assertAlmostEqual(act["stale_days"], 3.0)
            # 5 матчей за последние 30 дней (3, 5, 8, 15, 25 дней назад)
            self.assertEqual(act["recent_matches_30d"], 5)
            # 3 победы из 5 завершённых матчей = 0.6
            self.assertAlmostEqual(act["recent_winrate"], 0.6)
            self.assertEqual(act["sample_size"], 5)

            # Чтение из кэша через 2 дня пересчитывает stale_days -> 5.0
            act_later = fetch_player_activity(
                pid,
                "api-key",
                cache=cache,
                now_ts=now + 2 * 86400,
                throttler=RateLimiter(min_interval=0.0),
                http_get_fn=fake_get,
            )
            self.assertEqual(calls, 1)
            self.assertAlmostEqual(act_later["stale_days"], 5.0)

    def test_summarize_team_faceit_and_enrich(self) -> None:
        players = [
            {
                "name": "p1",
                "elo": 3200,
                "verified": True,
                "stale_days": 5.0,
                "faceit_maps": {
                    "mirage": {"matches": 100, "winrate": 0.60},
                    "ancient": {"matches": 40, "winrate": 0.50},
                },
            },
            {
                "name": "p2",
                "elo": 2900,
                "verified": True,
                "stale_days": 75.0,
                "cs2_stats": {
                    "maps": {
                        "Mirage": {"matches": 200, "winrate": 0.54},
                        "nuke": {"matches": 50, "winrate": 0.44},
                    }
                },
            },
            {
                "name": "p3",
                "elo": 2500,
                "verified": True,
                "activity": {"stale_days": 110.0},
            },
            # Неподтверждённый игрок — не идёт в elo/stale/maps
            {"name": "p4", "elo": 1800, "verified": False, "stale_days": 200.0},
            # Запасной — полностью исключается
            {"name": "sub", "elo": 3500, "verified": True, "bench": True, "stale_days": 1.0},
        ]

        summary = summarize_team_faceit(players)
        self.assertEqual(summary["found_count"], 3)
        self.assertEqual(summary["total_count"], 4)
        self.assertAlmostEqual(summary["elo_avg"], 2866.7)
        self.assertEqual(summary["elo_min"], 2500)
        self.assertEqual(summary["elo_max"], 3200)
        self.assertEqual(summary["stale_60d_count"], 2)
        self.assertEqual(summary["stale_90d_count"], 1)
        # Mirage: (100*0.60 + 200*0.54) / 300 = 0.56
        self.assertEqual(summary["maps"]["mirage"]["matches"], 300)
        self.assertEqual(summary["maps"]["mirage"]["players"], 2)
        self.assertAlmostEqual(summary["maps"]["mirage"]["winrate"], 0.56)

        # Пустой список
        empty = summarize_team_faceit([])
        self.assertIsNone(empty["elo_avg"])
        self.assertEqual(empty["found_count"], 0)
        self.assertEqual(empty["maps"], {})

    def test_enrich_players_faceit(self) -> None:
        def fake_get(url: str, headers=None, timeout=20):
            if "/stats/cs2" in url:
                return 200, json.dumps({
                    "lifetime": {"Matches": "50", "Win Rate %": "60", "Average K/D Ratio": "1.15"},
                    "segments": [{"label": "Ancient", "type": "Map", "mode": "5v5", "stats": {"Matches": "20", "Win Rate %": "65"}}],
                })
            if "/history" in url:
                return 200, json.dumps({"items": []})
            return 404, ""

        base = [{"name": "a", "faceit_id": "id-1", "elo": 3000}]
        enriched = enrich_players_faceit(base, "key", http_get_fn=fake_get, sleep_fn=lambda _: None)
        self.assertEqual(enriched[0]["faceit_maps"]["ancient"]["winrate"], 0.65)
        self.assertIsNone(enriched[0]["stale_days"])


class TestHltvData(unittest.TestCase):
    def test_parse_short_manual_note_english(self) -> None:
        raw = "rank #45, rating 1.09, form WWLWW, mirage 67% (12), ancient 58% (10), inferno 30% (7)"
        parsed = parse_hltv_text(raw)
        self.assertEqual(parsed["rank"], 45)
        self.assertAlmostEqual(parsed["avg_rating"], 1.09)
        self.assertEqual(parsed["recent_form"], ["W", "W", "L", "W", "W"])
        self.assertEqual(parsed["maps"]["mirage"], {"played": 12, "winrate": 0.67})
        self.assertEqual(parsed["maps"]["ancient"], {"played": 10, "winrate": 0.58})
        self.assertEqual(parsed["maps"]["inferno"], {"played": 7, "winrate": 0.3})
        self.assertEqual(parsed["standin_info"], "none")
        self.assertIsNone(parsed["matches_together"])

    def test_parse_short_manual_note_russian_and_standin(self) -> None:
        raw = (
            "ранк 62; рейтинг 1,04; форма В-П-В-В-П; стендин: awp; "
            "сыграно вместе 18; dust2 70% (10), nuke 40% (5)"
        )
        parsed = parse_hltv_text(raw)
        self.assertEqual(parsed["rank"], 62)
        self.assertAlmostEqual(parsed["avg_rating"], 1.04)
        self.assertEqual(parsed["recent_form"], ["W", "L", "W", "W", "L"])
        self.assertEqual(parsed["standin_info"], "igl_or_awp")
        self.assertEqual(parsed["matches_together"], 18)
        self.assertEqual(parsed["maps"]["dust2"], {"played": 10, "winrate": 0.7})
        self.assertEqual(parsed["maps"]["nuke"], {"played": 5, "winrate": 0.4})

    def test_parse_real_hltv_team_page_copypaste(self) -> None:
        copypaste = """
        https://www.hltv.org/team/11811/monte
        Monte
        World ranking
        #45
        Valve ranking
        #41
        Weeks in top30 for core
        0
        Average player age
        21.4
        Coach
        lmbt

        Recent matches
        W L W W L

        Maps
        Last 3 months
        Mirage
        66.7%
        12 maps
        Ancient
        58.3%
        10 maps
        Inferno
        30.0%
        7 maps
        Nuke
        0.0%
        2 maps
        """
        parsed = parse_hltv_text(copypaste)
        self.assertEqual(parsed["source_url"], "https://www.hltv.org/team/11811/monte")
        # World ranking приоритетнее Valve ranking
        self.assertEqual(parsed["rank"], 45)
        self.assertEqual(parsed["recent_form"], ["W", "L", "W", "W", "L"])
        self.assertEqual(parsed["maps"]["mirage"], {"played": 12, "winrate": 0.667})
        self.assertEqual(parsed["maps"]["ancient"], {"played": 10, "winrate": 0.583})
        self.assertEqual(parsed["maps"]["inferno"], {"played": 7, "winrate": 0.3})
        self.assertEqual(parsed["maps"]["nuke"], {"played": 2, "winrate": 0.0})

    def test_parse_hltv_stats_page_rating_2_1_not_confused(self) -> None:
        stats_paste = """
        https://www.hltv.org/stats/teams/11811/monte
        Team stats
        Maps played
        42
        Wins / draws / losses
        25 / 0 / 17
        K/D Ratio
        1.06
        Rating 2.1
        1.09
        """
        parsed = parse_hltv_text(stats_paste)
        self.assertAlmostEqual(parsed["avg_rating"], 1.09)
        self.assertEqual(parsed["matches_together"], 42)
        self.assertEqual(parsed["source_url"], "https://www.hltv.org/stats/teams/11811/monte")

    def test_parse_hltv_player_table_average_rating(self) -> None:
        table_paste = """
        Player   Maps   K-D Diff   K/D    Rating 2.1
        DemQQ    45     +82        1.12   1.14
        Woro2k   45     +120       1.18   1.18
        kRaSnaL  45     +10        1.02   1.06
        sdy      45     +30        1.05   1.08
        br0      45     -15        0.98   1.04
        """
        parsed = parse_hltv_text(table_paste)
        # (1.14 + 1.18 + 1.06 + 1.08 + 1.04) / 5 = 1.10
        self.assertAlmostEqual(parsed["avg_rating"], 1.10)

    def test_parse_wl_maps_and_standin_variants_and_prose(self) -> None:
        text = (
            "stand-in rifler playing today, 9 matches together. "
            "Mirage 8W 4L, Ancient 6W-4L. They usually ban Vertigo."
        )
        parsed = parse_hltv_text(text)
        self.assertEqual(parsed["standin_info"], "rifle")
        self.assertEqual(parsed["matches_together"], 9)
        self.assertEqual(parsed["maps"]["mirage"], {"played": 12, "winrate": 0.6667})
        self.assertEqual(parsed["maps"]["ancient"], {"played": 10, "winrate": 0.6})
        # Упоминание Vertigo без цифр не должно добавлять фиктивную запись
        self.assertNotIn("vertigo", parsed["maps"])

        self.assertEqual(parse_hltv_text("playing with a standin")["standin_info"], "unknown")
        self.assertEqual(parse_hltv_text("no standins, full roster")["standin_info"], "none")

        # Граничные проценты: 1% -> 0.01 (не 1.0!), 100% -> 1.0
        edge = parse_hltv_text("mirage 1% (100), overpass 100% (3)")
        self.assertAlmostEqual(edge["maps"]["mirage"]["winrate"], 0.01)
        self.assertAlmostEqual(edge["maps"]["overpass"]["winrate"], 1.0)

    def test_normalize_hltv_dict_and_dataclass(self) -> None:
        raw = {
            "hltv_rank": "#28",
            "rating": "1,12",
            "form": "w-l-w",
            "maps": {"de_Mirage": {"matches": "14", "winrate": "64.3%"}},
            "standin": "IGL",
            "matches_together": "22",
            "url": "https://www.hltv.org/team/7020/spirit",
        }
        norm = normalize_hltv_dict(raw)
        obj = HltvTeamStats.from_dict(raw)
        self.assertEqual(obj.to_dict(), norm)
        self.assertEqual(norm["rank"], 28)
        self.assertAlmostEqual(norm["avg_rating"], 1.12)
        self.assertEqual(norm["recent_form"], ["W", "L", "W"])
        self.assertEqual(norm["maps"]["mirage"], {"played": 14, "winrate": 0.643})
        self.assertEqual(norm["standin_info"], "igl_or_awp")
        self.assertEqual(norm["matches_together"], 22)

    def test_build_research_links(self) -> None:
        links = build_research_links("Team Spirit")
        self.assertEqual(links["team"], "Team Spirit")
        self.assertEqual(links["hltv"], "https://www.hltv.org/search?query=Team+Spirit")
        self.assertEqual(links["bo3"], "https://bo3.gg/search?q=Team+Spirit")
        self.assertEqual(
            links["liquipedia"],
            "https://liquipedia.net/counterstrike/index.php?search=Team+Spirit",
        )

    def test_vrs_markdown_fetch_cache_and_offline_fallback(self) -> None:
        md = """
        # Valve Regional Standings - Global

        | Standing | Points | Team Name | Roster |
        | :--- | :--- | :--- | :--- |
        | 1 | 1980 | **Team Spirit** | chopper, sh1ro, magixx, zont1x, donk |
        | 42 | 1120 | [Monte](https://example.com) | DemQQ, Woro2k, sdy, kRaSnaL, br0 |
        """
        parsed = parse_vrs_markdown(md)
        self.assertEqual(parsed["teamspirit"]["rank"], 1)
        self.assertEqual(parsed["teamspirit"]["points"], 1980)
        self.assertEqual(len(parsed["teamspirit"]["roster"]), 5)
        self.assertEqual(lookup_vrs_rank("Spirit", parsed)["rank"], 1)
        self.assertEqual(lookup_vrs_rank("Monte", parsed)["rank"], 42)

        calls = 0

        def fake_gh(url: str, headers=None, timeout=15):
            nonlocal calls
            calls += 1
            if url.endswith("/contents/live"):
                return 200, json.dumps([{"name": "2026", "type": "dir"}])
            if url.endswith("/contents/live/2026"):
                return 200, json.dumps([
                    {
                        "name": "standings_global_2026_12_01.md",
                        "download_url": "https://raw.githubusercontent.com/mock/standings.md",
                    }
                ])
            if "standings.md" in url:
                return 200, md
            return 404, ""

        with CacheStore(db_path=":memory:") as cache:
            data1 = fetch_vrs_standings(cache=cache, http_get_fn=fake_gh)
            self.assertEqual(data1["monte"]["rank"], 42)
            first_calls = calls
            # Повторный запрос идёт из кэша
            data2 = fetch_vrs_standings(cache=cache, http_get_fn=fake_gh)
            self.assertEqual(data2, data1)
            self.assertEqual(calls, first_calls)

        # Оффлайн фоллбек — тихо возвращает {}
        def offline_get(url: str, headers=None, timeout=15):
            return 0, ""

        self.assertEqual(fetch_vrs_standings(http_get_fn=offline_get), {})


if __name__ == "__main__":
    unittest.main()
