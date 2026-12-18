"""Интеграционные тесты для app/elo_app.py (CLI, кэш, CSV, HTTP API веб-сервера).

Полностью оффлайн (без реальных сетевых запросов и без зависимости от TCP-сокетов).
"""
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
from unittest import mock

from app import elo_app


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_SCRIPT = os.path.join(REPO_ROOT, "app", "elo_app.py")


def _sample_match_payload():
    return {
        "tournament": "CCT Season 2 Europe",
        "format": "BO3",
        "expected_maps": ["Mirage", "Dust 2", "Ancient"],
        "lineups_confirmed": True,
        "suspicious_tournament": False,
        "bankroll_stage": "calibration",
        "team_a": {
            "name": "Alpha Squad",
            "players": [
                {"name": "a1", "elo": 3180, "verified": True, "stale_days": 5},
                {"name": "a2", "elo": 3140, "verified": True, "stale_days": 3},
                {"name": "a3", "elo": 3100, "verified": True, "stale_days": 7},
                {"name": "a4", "elo": 3080, "verified": True, "stale_days": 2},
                {"name": "a5", "elo": 3060, "verified": True, "stale_days": 4},
            ],
            "hltv_text": (
                "World ranking #58\nRating 2.1: 1.05\nRecent form: W W L W L\n"
                "Mirage 58% (10)\nDust 2 55% (8)\nAncient 54% (10)\nMatches together: 35"
            ),
            "context": {"ping_advantage": 0, "motivation": "normal", "fatigue": False},
        },
        "team_b": {
            "name": "Beta Mix",
            "players": [
                {"name": "b1", "elo": 3040, "verified": True, "stale_days": 6},
                {"name": "b2", "elo": 3010, "verified": True, "stale_days": 8},
                {"name": "b3", "elo": 2990, "verified": True, "stale_days": 4},
                {"name": "b4", "elo": 2960, "verified": True, "stale_days": 9},
                {"name": "b5", "elo": 2940, "verified": True, "stale_days": 11},
            ],
            "hltv_text": (
                "World ranking #76\nRating 2.1: 1.02\nRecent form: L W L L W\n"
                "Mirage 48% (10)\nDust 2 50% (11)\nAncient 46% (7)\nMatches together: 22"
            ),
            "context": {"ping_advantage": 0, "motivation": "normal", "fatigue": False},
        },
        "odds": {
            "Фонбет": [1.44, 2.70],
            "Винлайн": [1.46, 2.65],
            "Бетбум": [1.42, 2.75],
            "Лига Ставок": [1.41, 2.72],
        },
        "pinnacle_open": [1.42, 2.85],
        "pinnacle_current": [1.41, 2.88],
    }


class _MemSocket:
    """In-memory сокет для прогона реального BaseHTTPRequestHandler по HTTP/1.1 без TCP."""

    def __init__(self, raw_request: bytes):
        self._rfile = io.BytesIO(raw_request)
        self._wfile = io.BytesIO()

    def makefile(self, mode="rb", buffering=-1):
        if "r" in mode:
            return self._rfile
        return self._wfile

    def sendall(self, data: bytes):
        self._wfile.write(data)

    def response_bytes(self) -> bytes:
        return self._wfile.getvalue()


class _DummyServer:
    def shutdown(self):
        pass


def _dispatch_http(method: str, path: str, json_body=None, form_body=None):
    """Выполняет полный HTTP/1.1 запрос через elo_app.Handler и парсит статус, заголовки и тело."""
    headers = {"Host": "127.0.0.1:8765", "Connection": "close"}
    body_bytes = b""
    if json_body is not None:
        body_bytes = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif form_body is not None:
        body_bytes = urllib.parse.urlencode(form_body).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if body_bytes:
        headers["Content-Length"] = str(len(body_bytes))

    head_lines = [f"{method} {path} HTTP/1.1"]
    for k, v in headers.items():
        head_lines.append(f"{k}: {v}")
    raw_req = ("\r\n".join(head_lines) + "\r\n\r\n").encode("utf-8") + body_bytes

    sock = _MemSocket(raw_req)
    elo_app.Handler(sock, ("127.0.0.1", 12345), _DummyServer())
    raw_resp = sock.response_bytes()

    head_raw, _, resp_body = raw_resp.partition(b"\r\n\r\n")
    lines = head_raw.decode("utf-8", "replace").split("\r\n")
    status_code = int(lines[0].split()[1])
    resp_headers = {}
    for ln in lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            resp_headers[k.strip()] = v.strip()
    return status_code, resp_body.decode("utf-8", "replace"), resp_headers


class TestCliIntegration(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.env = os.environ.copy()
        self.env["CS_ELO_RESULTS"] = self.tmpdir.name
        self.env["CS_ELO_CACHE"] = os.path.join(self.tmpdir.name, "cache.sqlite")
        self.env.pop("FACEIT_API_KEY", None)

    def tearDown(self):
        self.tmpdir.cleanup()

    def _run_cli(self, *args):
        return subprocess.run(
            [sys.executable, APP_SCRIPT, *args],
            cwd=REPO_ROOT,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=20,
        )

    def test_cli_demo_text_and_csv(self):
        proc = self._run_cli("demo")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Demo Wolves - 4210", proc.stdout)
        self.assertIn("Demo Hawks", proc.stdout)
        csvs = [f for f in os.listdir(self.tmpdir.name) if f.endswith(".csv")]
        self.assertEqual(len(csvs), 1)

    def test_cli_json_demo(self):
        proc = self._run_cli("--json", "demo")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["source"], "demo")
        self.assertEqual(len(data["teams"]), 3)
        first = data["teams"][0]
        self.assertIn("elo_eff", first)
        self.assertIn("faceit_summary", first)
        self.assertIn("links", first)
        self.assertIn("hltv.org", first["links"]["hltv"])
        self.assertIn("bo3.gg", first["links"]["bo3"])

    def test_cli_analyze_and_journal_summary(self):
        match_path = os.path.join(self.tmpdir.name, "match.json")
        with open(match_path, "w", encoding="utf-8") as fh:
            json.dump(_sample_match_payload(), fh, ensure_ascii=False)

        # Карточка текстом + сохранение в журнал
        proc_card = self._run_cli("--analyze", match_path, "--save-journal", "--note", "cli test")
        self.assertEqual(proc_card.returncode, 0, proc_card.stderr)
        self.assertIn("МАТЧ: Alpha Squad vs Beta Mix", proc_card.stdout)
        self.assertIn("ВЕРДИКТ:", proc_card.stdout)
        self.assertIn("Статистика HLTV:", proc_card.stdout)
        self.assertIn("ПРОВЕРКА СКЕПТИКА:", proc_card.stdout)

        # Анализ в JSON
        proc_json = self._run_cli("--analyze", match_path, "--json")
        self.assertEqual(proc_json.returncode, 0, proc_json.stderr)
        res = json.loads(proc_json.stdout)
        self.assertEqual(res["recommendation"]["verdict"], "BET")
        self.assertEqual(res["recommendation"]["bookmaker"], "Винлайн")
        self.assertIn("card", res)
        self.assertEqual(res["expected_maps"], ["mirage", "dust2", "ancient"])

        # Сводка журнала текстом и JSON
        proc_sum = self._run_cli("--journal-summary")
        self.assertEqual(proc_sum.returncode, 0, proc_sum.stderr)
        self.assertIn("СВОДКА ЖУРНАЛА СТАВОК", proc_sum.stdout)
        self.assertIn("Всего записей: 1", proc_sum.stdout)

        proc_sum_json = self._run_cli("--journal-summary", "--json")
        self.assertEqual(proc_sum_json.returncode, 0, proc_sum_json.stderr)
        sdata = json.loads(proc_sum_json.stdout)
        self.assertEqual(sdata["summary"]["total_entries"], 1)
        self.assertEqual(sdata["summary"]["total_bets"], 1)


class TestCacheCsvAndFaceitFixes(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.old_results = os.environ.get("CS_ELO_RESULTS")
        self.old_cache = os.environ.get("CS_ELO_CACHE")
        os.environ["CS_ELO_RESULTS"] = self.tmpdir.name
        os.environ["CS_ELO_CACHE"] = os.path.join(self.tmpdir.name, "cache.sqlite")
        elo_app.clear_all_caches()

    def tearDown(self):
        if elo_app._CACHE is not None:
            elo_app._CACHE.close()
            elo_app._CACHE = None
            elo_app._CACHE_PATH = None
        if self.old_results is None:
            os.environ.pop("CS_ELO_RESULTS", None)
        else:
            os.environ["CS_ELO_RESULTS"] = self.old_results
        if self.old_cache is None:
            os.environ.pop("CS_ELO_CACHE", None)
        else:
            os.environ["CS_ELO_CACHE"] = self.old_cache
        self.tmpdir.cleanup()

    def test_csv_does_not_overwrite_same_day_text_mode(self):
        res1 = elo_app.finish(
            "Список команд (вставлен текстом)",
            "text",
            [{"name": "Team One", "players": [{"name": "p1", "elo": 3100, "level": 10}]}],
        )
        res2 = elo_app.finish(
            "Список команд (вставлен текстом)",
            "text",
            [{"name": "Team Two", "players": [{"name": "p2", "elo": 2900, "level": 10}]}],
        )
        self.assertNotEqual(res1["csv"], res2["csv"])
        self.assertTrue(os.path.exists(res1["csv"]))
        self.assertTrue(os.path.exists(res2["csv"]))

    def test_faceit_team_search_uses_faceit_get_with_cache_and_retry(self):
        calls = []

        def fake_http_get(url, ua, timeout=25, headers=None):
            calls.append(url)
            if len(calls) == 1:
                return 429, ""
            return 200, json.dumps({
                "payload": [{
                    "id": "team-123",
                    "name": "ZOTIX",
                    "nickname": "ZOTIX",
                    "game": "cs2",
                    "members": [{"id": "u1"}, {"id": "u2"}, {"id": "u3"}, {"id": "u4"}, {"id": "u5"}],
                }]
            })

        with mock.patch.object(elo_app, "http_get", side_effect=fake_http_get), \
                mock.patch.object(elo_app.time, "sleep", return_value=None):
            cands1 = elo_app.faceit_team_search("ZOTIX")
            self.assertEqual(len(cands1), 1)
            self.assertEqual(cands1[0]["id"], "team-123")
            self.assertEqual(len(calls), 2)  # 429 -> retry -> 200

            # Второй вызов берётся из SQLite-кэша без HTTP-запроса
            cands2 = elo_app.faceit_team_search("ZOTIX")
            self.assertEqual(len(cands2), 1)
            self.assertEqual(len(calls), 2)

    def test_lp_api_disk_cache_and_clear(self):
        calls = []

        def fake_http_get(url, ua, timeout=25, headers=None):
            calls.append(url)
            return 200, json.dumps({"query": {"pages": [{"title": "s1mple"}]}})

        with mock.patch.object(elo_app, "http_get", side_effect=fake_http_get), \
                mock.patch.object(elo_app.time, "sleep", return_value=None):
            d1 = elo_app.lp_api({"action": "query", "titles": "s1mple", "format": "json"})
            d2 = elo_app.lp_api({"action": "query", "titles": "s1mple", "format": "json"})
            self.assertEqual(d1, d2)
            self.assertEqual(len(calls), 1)

            cleared = elo_app.clear_all_caches()
            self.assertGreaterEqual(cleared, 1)
            elo_app.lp_api({"action": "query", "titles": "s1mple", "format": "json"})
            self.assertEqual(len(calls), 2)

    def test_lookup_teams_enrichment_with_key_and_stale_metrics(self):
        teams = [{
            "name": "Alpha",
            "players": [
                {"name": "p1", "page": None, "faceit_id": "id1", "faceit_nick": "p1", "elo": 3300, "level": 10, "verified": True},
                {"name": "p2", "page": None, "faceit_id": "id2", "faceit_nick": "p2", "elo": 2600, "level": 10, "verified": True},
            ],
        }]

        def fake_enrich(players, api_key, cache=None):
            out = []
            for p in players:
                item = dict(p)
                item["stale_days"] = 75.0 if p["name"] == "p2" else 5.0
                item["faceit_maps"] = {"mirage": {"matches": 20, "winrate": 0.65}}
                out.append(item)
            return out

        with mock.patch.object(elo_app, "faceit_key", return_value="11111111-2222-3333-4444-555555555555"), \
                mock.patch.object(elo_app, "lp_faceit_refs", return_value={}), \
                mock.patch.object(elo_app, "enrich_players_faceit", side_effect=fake_enrich):
            res = elo_app.lookup_teams(teams, "Test Cup", "text", log=lambda _: None, enrich=True)
            t = res["teams"][0]
            self.assertEqual(t["avg"], 2950)
            self.assertLess(t["elo_eff"], t["avg"])  # штраф за слабое звено (2600 vs 2950)
            self.assertEqual(t["stale_60_count"], 1)
            self.assertIn("mirage", t["faceit_summary"]["maps"])
            self.assertAlmostEqual(t["faceit_summary"]["maps"]["mirage"]["winrate"], 0.65, places=2)


class TestWebServerIntegration(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.old_results = os.environ.get("CS_ELO_RESULTS")
        self.old_cache = os.environ.get("CS_ELO_CACHE")
        os.environ["CS_ELO_RESULTS"] = self.tmpdir.name
        os.environ["CS_ELO_CACHE"] = os.path.join(self.tmpdir.name, "cache.sqlite")
        elo_app.clear_all_caches()
        elo_app.JOB.update(state="idle", log=[], result=None, error=None, url="")

    def tearDown(self):
        if elo_app._CACHE is not None:
            elo_app._CACHE.close()
            elo_app._CACHE = None
            elo_app._CACHE_PATH = None
        if self.old_results is None:
            os.environ.pop("CS_ELO_RESULTS", None)
        else:
            os.environ["CS_ELO_RESULTS"] = self.old_results
        if self.old_cache is None:
            os.environ.pop("CS_ELO_CACHE", None)
        else:
            os.environ["CS_ELO_CACHE"] = self.old_cache
        self.tmpdir.cleanup()

    def test_homepage_three_tabs_and_no_cdn(self):
        code, html_body, _ = _dispatch_http("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("FACEIT Elo", html_body)
        self.assertIn("Турнир (Elo)", html_body)
        self.assertIn("Анализ матча (Ставки)", html_body)
        self.assertIn("Журнал ставок", html_body)
        self.assertIn("an-low-faceit-a", html_body)
        self.assertIn("an-low-faceit-b", html_body)
        self.assertIn("Китай / Корея (5EWin / PW)", html_body)
        self.assertIn("low_faceit_reliability", html_body)
        self.assertIn("unranked", html_body)
        for cdn in ("cdnjs.", "jsdelivr.net", "unpkg.com", "fonts.googleapis.com", "bootstrap"):
            self.assertNotIn(cdn, html_body.lower())

    def test_demo_run_and_tournament_json(self):
        code, _, headers = _dispatch_http("POST", "/run", form_body={"url": "demo"})
        self.assertEqual(code, 303)
        self.assertEqual(headers.get("Location"), "/job")

        # Ждём завершения фоновой задачи demo
        for _ in range(40):
            _, st_raw, _ = _dispatch_http("GET", "/api/state")
            if json.loads(st_raw)["state"] == "done":
                break
            time.sleep(0.05)

        code_job, job_html, _ = _dispatch_http("GET", "/job")
        self.assertEqual(code_job, 200)
        self.assertIn("Demo Hawks", job_html)
        self.assertIn("эфф.", job_html)
        self.assertIn("HLTV ↗", job_html)
        self.assertIn("Bo3.gg ↗", job_html)

        code_j, j_raw, headers_j = _dispatch_http("GET", "/api/tournament/json?download=1")
        self.assertEqual(code_j, 200)
        self.assertIn("attachment;", headers_j.get("Content-Disposition", ""))
        tdata = json.loads(j_raw)
        self.assertEqual(len(tdata["teams"]), 3)
        self.assertIn("elo_eff", tdata["teams"][0])

    def test_hltv_parse_analyze_and_journal_endpoints(self):
        # 1. /api/hltv-parse
        code, raw, _ = _dispatch_http(
            "POST",
            "/api/hltv-parse",
            json_body={"text": "rank #38, rating 1.12, form WWLWW, mirage 67% (12), standin rifle"},
        )
        self.assertEqual(code, 200)
        parsed = json.loads(raw)
        self.assertEqual(parsed["rank"], 38)
        self.assertAlmostEqual(parsed["avg_rating"], 1.12, places=2)
        self.assertEqual(parsed["standin_info"], "rifle")
        self.assertAlmostEqual(parsed["maps"]["mirage"]["winrate"], 0.67, places=2)
        self.assertEqual(parsed["maps"]["mirage"]["played"], 12)

        # 2. /api/analyze
        code, raw, _ = _dispatch_http("POST", "/api/analyze", json_body=_sample_match_payload())
        self.assertEqual(code, 200)
        analysis = json.loads(raw)
        self.assertEqual(analysis["recommendation"]["verdict"], "BET")
        self.assertEqual(analysis["recommendation"]["bookmaker"], "Винлайн")
        self.assertGreater(analysis["adjustments"]["hltv"]["total"], 0)
        self.assertIn("Alpha Squad vs Beta Mix", analysis["card"])

        # 3. /api/journal/add
        code, raw, _ = _dispatch_http(
            "POST",
            "/api/journal/add",
            json_body={"result": analysis, "note": "web ui test"},
        )
        self.assertEqual(code, 200)
        added = json.loads(raw)
        entry_id = added["entry"]["id"]
        self.assertEqual(added["summary"]["total_entries"], 1)

        # 4. /api/journal
        code, raw, _ = _dispatch_http("GET", "/api/journal")
        self.assertEqual(code, 200)
        jr = json.loads(raw)
        self.assertEqual(len(jr["entries"]), 1)
        self.assertEqual(jr["entries"][0]["id"], entry_id)

        # 5. /api/journal/settle
        code, raw, _ = _dispatch_http(
            "POST",
            "/api/journal/settle",
            json_body={"id": entry_id, "outcome": "WIN", "closing_odds": 1.40},
        )
        self.assertEqual(code, 200)
        settled = json.loads(raw)
        self.assertEqual(settled["entry"]["outcome"], "WIN")
        self.assertGreater(settled["entry"]["pnl_pct"], 0)
        self.assertGreater(settled["entry"]["clv_pct"], 0)
        self.assertEqual(settled["summary"]["wins"], 1)
        self.assertEqual(settled["summary"]["winrate_pct"], 100.0)

        # 6. Ошибки валидации settle (400 / 404)
        code_bad, _, _ = _dispatch_http(
            "POST",
            "/api/journal/settle",
            json_body={"id": entry_id, "outcome": "INVALID"},
        )
        self.assertEqual(code_bad, 400)
        code_miss, _, _ = _dispatch_http(
            "POST",
            "/api/journal/settle",
            json_body={"id": "nonexistent-id", "outcome": "WIN"},
        )
        self.assertEqual(code_miss, 404)

        # 7. /api/cache/clear и /api/cache/stats
        code_clr, raw_clr, _ = _dispatch_http("POST", "/api/cache/clear")
        self.assertEqual(code_clr, 200)
        self.assertIn("cleared", json.loads(raw_clr))

        code_st, raw_st, _ = _dispatch_http("GET", "/api/cache/stats")
        self.assertEqual(code_st, 200)
        self.assertIn("backend", json.loads(raw_st))

    def test_api_analyze_low_faceit_reliability_and_unranked_flow(self):
        # 1) TYLOO (#32, 2/5 FACEIT, low_faceit_reliability=True) vs Stallions (unranked) -> TYLOO фаворит, нет красного флага FACEIT
        payload_tyloo = {
            "tournament": "eXTREMESLAND 2026",
            "format": "BO3",
            "lineups_confirmed": True,
            "team_a": {
                "name": "TYLOO",
                "players": [
                    {"name": "JamYoung", "elo": 3219, "verified": True, "stale_days": 2},
                    {"name": "Mercury", "elo": 3075, "verified": True, "stale_days": 2},
                    {"name": "Jee", "elo": None, "verified": False},
                    {"name": "Zero", "elo": None, "verified": False},
                    {"name": "L1haNg", "elo": None, "verified": False},
                ],
                "hltv_text": "World ranking #32\nRecent form: W W W L W",
                "context": {"low_faceit_reliability": True},
            },
            "team_b": {
                "name": "Stallions",
                "players": [
                    {"name": "0scar", "elo": 4030, "verified": True, "stale_days": 2},
                    {"name": "sry", "elo": 2890, "verified": True, "stale_days": 2},
                    {"name": "dodz", "elo": 3380, "verified": True, "stale_days": 2},
                    {"name": "NAKO", "elo": 3503, "verified": True, "stale_days": 2},
                    {"name": "b1lal", "elo": 3534, "verified": True, "stale_days": 2},
                ],
                "hltv_text": "",
                "context": {"low_faceit_reliability": False},
            },
            "odds": {"Фонбет": [1.55, 2.45]},
        }
        code, raw, _ = _dispatch_http("POST", "/api/analyze", json_body=payload_tyloo)
        self.assertEqual(code, 200)
        res = json.loads(raw)
        self.assertTrue(res["team_a"]["low_faceit_reliability"])
        self.assertEqual(res["adjustments"]["faceit_elo_weight"], 0.0)
        self.assertTrue(res["adjustments"]["hltv"]["unranked_inferred_b"])
        self.assertGreater(res["probabilities"]["prob_a"], 0.70)
        self.assertFalse(any("FACEIT" in f for f in res["skeptic"]["red_flags"]))
        self.assertTrue(res["skeptic"]["notes"])
        self.assertIn("5EWin/PW", res["card"])

        # 2) Maestro (0/5 FACEIT, low_faceit_reliability=True, БЕЗ HLTV) -> красный флаг и SKIP
        payload_maestro = copy.deepcopy(payload_tyloo)
        payload_maestro["team_a"]["name"] = "Maestro"
        payload_maestro["team_a"]["players"] = [{"name": f"m{i}", "elo": None, "verified": False} for i in range(5)]
        payload_maestro["team_a"]["hltv_text"] = ""
        code2, raw2, _ = _dispatch_http("POST", "/api/analyze", json_body=payload_maestro)
        self.assertEqual(code2, 200)
        res2 = json.loads(raw2)
        self.assertEqual(res2["recommendation"]["verdict"], "SKIP")
        self.assertTrue(any("FACEIT" in f for f in res2["skeptic"]["red_flags"]))

    def test_player_teams_and_team_roster_endpoints_and_ui(self):
        fake_users = {
            "u-ballik": {
                "id": "u-ballik",
                "nickname": "ballik",
                "games": {"cs2": {"faceit_elo": 3398, "skill_level": 10}},
                "friends": [],
            },
            "u-gabzz": {
                "id": "u-gabzz",
                "nickname": "Gabzzzs",
                "games": {"cs2": {"faceit_elo": 2806, "skill_level": 10}},
                "friends": [],
            },
            "u-rogue": {
                "id": "u-rogue",
                "nickname": "rogue7400",
                "games": {"cs2": {"faceit_elo": 3097, "skill_level": 10}},
                "friends": [],
            },
        }
        fake_team = {
            "id": "t-vasteras",
            "name": "Vasteras Esport",
            "nickname": "VEF2",
            "game": "cs2",
            "members_ids": ["u-ballik", "u-gabzz", "u-rogue"],
            "updated_at": "2026-12-06T13:23:11.566Z",
        }

        def fake_faceit_get(path, cache_ttl=None):
            if path.startswith("/api/users/v1/nicknames/ballik"):
                return fake_users["u-ballik"]
            if path.startswith("/api/users/v1/users/"):
                uid = path.split("/")[-1]
                return fake_users.get(uid)
            if path.startswith("/api/teams/v3/teams?"):
                if "userId=u-ballik" in path:
                    return [fake_team]
                return []
            if path == "/api/teams/v3/teams/t-vasteras":
                return fake_team
            return None

        with mock.patch.object(elo_app, "faceit_get", side_effect=fake_faceit_get):
            # 400 при пустых параметрах
            code400, _, _ = _dispatch_http("GET", "/api/player/teams")
            self.assertEqual(code400, 400)
            code400r, _, _ = _dispatch_http("GET", "/api/team/roster")
            self.assertEqual(code400r, 400)

            # 404 для несуществующего игрока и команды
            code404, _, _ = _dispatch_http("GET", "/api/player/teams?nick=unknown_xyz")
            self.assertEqual(code404, 404)
            code404r, _, _ = _dispatch_http("GET", "/api/team/roster?id=missing-team")
            self.assertEqual(code404r, 404)

            # 200 /api/player/teams по нику
            code, raw, _ = _dispatch_http("GET", "/api/player/teams?nick=ballik")
            self.assertEqual(code, 200)
            pt = json.loads(raw)
            self.assertEqual(pt["player"]["nickname"], "ballik")
            self.assertIn("/players/ballik/teams", pt["player"]["teams_url"])
            self.assertEqual(len(pt["teams"]), 1)
            self.assertEqual(pt["teams"][0]["name"], "Vasteras Esport")
            self.assertEqual(pt["teams"][0]["members_count"], 3)

            # 200 /api/team/roster
            code_r, raw_r, _ = _dispatch_http("GET", "/api/team/roster?id=t-vasteras")
            self.assertEqual(code_r, 200)
            rd = json.loads(raw_r)
            self.assertEqual(rd["name"], "Vasteras Esport")
            self.assertEqual(rd["avg"], 3100)
            self.assertEqual([p["name"] for p in rd["players"]], ["ballik", "rogue7400", "Gabzzzs"])

        # Проверяем, что в HTML есть блок ручной проверки команд игрока и кнопка «Команды» в карточке
        code_h, html_home, _ = _dispatch_http("GET", "/")
        self.assertEqual(code_h, 200)
        self.assertIn("pt-manual-nick", html_home)
        self.assertIn("вкладка Teams по нику", html_home)
        html_res = elo_app.result_html({
            "title": "Test",
            "date": "2026-12-18 19:00",
            "found": 1,
            "total": 1,
            "unsure": 0,
            "bench": 0,
            "csv": "/tmp/test.csv",
            "teams": [{
                "name": "Västerås Esport",
                "avg": 3398,
                "elo_eff": 3398,
                "matched_faceit_team": {"id": "t-vasteras", "name": "Vasteras Esport", "members": 7},
                "players": [{
                    "name": "ballik",
                    "faceit_nick": "ballik",
                    "faceit_id": "u-ballik",
                    "elo": 3398,
                    "level": 10,
                    "verified": True,
                    "how": "вкладка команд FACEIT: «Vasteras Esport»",
                }],
            }],
        })
        self.assertIn("togglePlayerTeams(this)", html_res)
        self.assertIn("Vasteras Esport", html_res)


class TestPlayerTeamsTabDiscovery(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.old_results = os.environ.get("CS_ELO_RESULTS")
        self.old_cache = os.environ.get("CS_ELO_CACHE")
        os.environ["CS_ELO_RESULTS"] = self.tmpdir.name
        os.environ["CS_ELO_CACHE"] = os.path.join(self.tmpdir.name, "cache.sqlite")
        elo_app.clear_all_caches()

    def tearDown(self):
        if elo_app._CACHE is not None:
            elo_app._CACHE.close()
            elo_app._CACHE = None
            elo_app._CACHE_PATH = None
        if self.old_results is None:
            os.environ.pop("CS_ELO_RESULTS", None)
        else:
            os.environ["CS_ELO_RESULTS"] = self.old_results
        if self.old_cache is None:
            os.environ.pop("CS_ELO_CACHE", None)
        else:
            os.environ["CS_ELO_CACHE"] = self.old_cache
        self.tmpdir.cleanup()

    def test_diacritics_and_team_name_matching(self):
        self.assertEqual(elo_app.norm_nick("Västerås Esport"), "vasterasesport")
        self.assertEqual(elo_app.norm_nick("Þór"), "thor")
        self.assertEqual(elo_app.norm_nick("Æsi"), "aesi")
        self.assertEqual(elo_app.norm_nick("Ник_Йё"), "никйё")
        self.assertEqual(elo_app._team_name_score("Västerås Esport", "Vasteras Esport", "VEF2"), 2)
        self.assertEqual(elo_app._team_name_score("Þór", "THOR_", "THOR_"), 2)
        self.assertEqual(elo_app._team_name_score("KUUSAMO.gg", "KUUSAMO", "KMOgg"), 2)
        self.assertEqual(elo_app._team_name_score("INFURITY Gaming", "Infurity", "Infurity"), 2)
        # Академия не должна получать сильное совпадение (2) с основой
        self.assertLess(elo_app._team_name_score("Team Spirit", "Team Spirit Academy", "TSA"), 2)

    def test_lookup_resolves_team_via_player_teams_tab_and_replaces_namesake(self):
        # Сценарий Västerås Esport: нет ссылок Liquipedia, нет глобального результата поиска,
        # у rogue есть случайный однофамилец (2010), а у ballik на вкладке Teams — Vasteras Esport с Gabzzzs и rogue7400!
        users_by_nick = {
            "ballik": {
                "id": "id-ballik",
                "nickname": "ballik",
                "games": {"cs2": {"faceit_elo": 3398, "skill_level": 10}},
                "friends": [],
            },
            "rogue": {
                "id": "id-rogue-fake",
                "nickname": "rogue",
                "games": {"cs2": {"faceit_elo": 2010, "skill_level": 10}},
                "friends": [],
            },
        }
        users_by_id = {
            "id-ballik": users_by_nick["ballik"],
            "id-rogue-fake": users_by_nick["rogue"],
            "id-gabzzzs": {
                "id": "id-gabzzzs",
                "nickname": "Gabzzzs",
                "games": {"cs2": {"faceit_elo": 2806, "skill_level": 10}},
                "friends": [],
            },
            "id-rogue7400": {
                "id": "id-rogue7400",
                "nickname": "rogue7400",
                "games": {"cs2": {"faceit_elo": 3097, "skill_level": 10}},
                "friends": [],
            },
        }
        teams_by_user = {
            "id-ballik": [{
                "id": "t-vasteras",
                "name": "Vasteras Esport",
                "nickname": "VEF2",
                "game": "cs2",
                "members_ids": ["id-ballik", "id-gabzzzs", "id-rogue7400"],
                "updated_at": "2026-12-06T13:23:11.566Z",
            }],
            "id-rogue-fake": [{
                "id": "t-ukwa",
                "name": "UKWA",
                "nickname": "UKWA",
                "game": "cs2",
                "members_ids": ["id-rogue-fake", "id-other1", "id-other2"],
                "updated_at": "2025-06-05T12:31:15.498Z",
            }],
        }

        def fake_faceit_get(path, cache_ttl=None):
            if path.startswith("/api/users/v1/nicknames/"):
                nick = urllib.parse.unquote(path.split("/")[-1]).lower()
                return users_by_nick.get(nick)
            if path.startswith("/api/users/v1/users/"):
                uid = urllib.parse.unquote(path.split("/")[-1])
                return users_by_id.get(uid)
            if path.startswith("/api/teams/v3/teams?"):
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
                uid = (qs.get("userId") or [""])[0]
                return teams_by_user.get(uid, [])
            if path.startswith("/api/searcher/v1/teams?"):
                return []  # Глобальный поиск пустой — проверяем именно вкладку Teams игрока!
            return None

        teams = [{
            "name": "Västerås Esport",
            "players": [
                {"name": "Gabzz", "page": None},
                {"name": "rogue", "page": None},
                {"name": "ballik", "page": None},
            ],
        }]
        with mock.patch.object(elo_app, "faceit_get", side_effect=fake_faceit_get), \
                mock.patch.object(elo_app, "faceit_key", return_value=""), \
                mock.patch.object(elo_app, "lp_faceit_refs", return_value={}):
            res = elo_app.lookup_teams(teams, "Epicbet Open 2", "text", log=lambda _: None, enrich=False)

        t = res["teams"][0]
        by_name = {p["name"]: p for p in t["players"]}
        self.assertTrue(by_name["ballik"]["verified"])
        self.assertEqual(by_name["ballik"]["elo"], 3398)
        self.assertTrue(by_name["Gabzz"]["verified"])
        self.assertEqual(by_name["Gabzz"]["faceit_nick"], "Gabzzzs")
        self.assertEqual(by_name["Gabzz"]["elo"], 2806)
        # Важно: случайный однофамилец rogue (2010) заменён на настоящего rogue7400 (3097)!
        self.assertTrue(by_name["rogue"]["verified"])
        self.assertEqual(by_name["rogue"]["faceit_nick"], "rogue7400")
        self.assertEqual(by_name["rogue"]["elo"], 3097)
        self.assertEqual(t["avg"], 3100)
        self.assertEqual(t["matched_faceit_team"]["name"], "Vasteras Esport")

    def test_lookup_confirms_shared_faceit_team_even_with_different_name_and_no_friends(self):
        # Два игрока не в друзьях и название FACEIT-команды не совпадает с турнирным,
        # но они состоят в одной общей CS2-команде на вкладке Teams — оба подтверждаются и находят 3-го!
        users_by_nick = {
            "alpha1": {"id": "u1", "nickname": "alpha1", "games": {"cs2": {"faceit_elo": 3000, "skill_level": 10}}, "friends": []},
            "beta2": {"id": "u2", "nickname": "beta2", "games": {"cs2": {"faceit_elo": 3200, "skill_level": 10}}, "friends": []},
        }
        users_by_id = {
            "u1": users_by_nick["alpha1"],
            "u2": users_by_nick["beta2"],
            "u3": {"id": "u3", "nickname": "gamma333", "games": {"cs2": {"faceit_elo": 3400, "skill_level": 10}}, "friends": []},
        }
        shared_team = {
            "id": "t-mix",
            "name": "SuperSecretMix",
            "nickname": "SSM",
            "game": "cs2",
            "members_ids": ["u1", "u2", "u3"],
            "updated_at": "2026-12-10T10:00:00Z",
        }

        def fake_faceit_get(path, cache_ttl=None):
            if path.startswith("/api/users/v1/nicknames/"):
                nick = urllib.parse.unquote(path.split("/")[-1]).lower()
                return users_by_nick.get(nick)
            if path.startswith("/api/users/v1/users/"):
                return users_by_id.get(path.split("/")[-1])
            if path.startswith("/api/teams/v3/teams?"):
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
                uid = (qs.get("userId") or [""])[0]
                return [shared_team] if uid in ("u1", "u2", "u3") else []
            return []

        teams = [{
            "name": "Sponsor Cup Roster",
            "players": [
                {"name": "alpha1", "page": None},
                {"name": "beta2", "page": None},
                {"name": "gamma3", "page": None},
            ],
        }]
        with mock.patch.object(elo_app, "faceit_get", side_effect=fake_faceit_get), \
                mock.patch.object(elo_app, "faceit_key", return_value=""), \
                mock.patch.object(elo_app, "lp_faceit_refs", return_value={}):
            res = elo_app.lookup_teams(teams, "Mix Cup", "text", log=lambda _: None, enrich=False)

        t = res["teams"][0]
        self.assertEqual(t["avg"], 3200)
        self.assertEqual(res["found"], 3)
        by_name = {p["name"]: p for p in t["players"]}
        self.assertEqual(by_name["gamma3"]["faceit_nick"], "gamma333")
        self.assertTrue(by_name["gamma3"]["verified"])

    def test_faceit_team_search_falls_back_for_diacritics_and_gg_suffix(self):
        queries = []

        def fake_faceit_get(path, cache_ttl=None):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
            q = (qs.get("query") or [""])[0]
            queries.append(q)
            if q.lower() == "vasteras esport":
                return [{
                    "id": "t-v",
                    "name": "Vasteras Esport",
                    "nickname": "VEF2",
                    "game": "cs2",
                    "members": [{"id": f"m{i}"} for i in range(5)],
                }]
            return []

        with mock.patch.object(elo_app, "faceit_get", side_effect=fake_faceit_get):
            res = elo_app.faceit_team_search("Västerås Esport")
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0]["name"], "Vasteras Esport")
            self.assertEqual(queries, ["Västerås Esport", "vasteras esport"])


if __name__ == "__main__":
    unittest.main()
