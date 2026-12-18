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


if __name__ == "__main__":
    unittest.main()
