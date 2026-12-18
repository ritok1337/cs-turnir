#!/usr/bin/env python3
"""cs-turnir: турнир CS2 (Liquipedia / HLTV) -> FACEIT Elo, анализ матчей и журнал ставок.

Запуск:
  python3 app/elo_app.py                         веб-страница на http://localhost:8765
  python3 app/elo_app.py <ссылка|текст|demo>     таблица в терминале + CSV
  python3 app/elo_app.py --json <ссылка|demo>    чистый JSON в stdout
  python3 app/elo_app.py --analyze <match.json>  анализ матча и карточка рекомендации
  python3 app/elo_app.py --journal-summary       сводка журнала ставок

Только стандартная библиотека Python 3.9+ и системный curl.
"""
import argparse
import copy
import csv
import datetime
import html
import json
import os
import re
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from app.betting_model import (
        analyze_match,
        compute_team_elo_base,
        format_recommendation_card,
    )
    from app.cache_store import (
        CacheStore,
        TTL_FACEIT_PROFILE,
        TTL_FACEIT_STATS,
        TTL_LIQUIPEDIA,
        default_cache_path,
    )
    from app.faceit_stats import (
        enrich_players_faceit,
        normalize_map_name,
        summarize_team_faceit,
    )
    from app.hltv_data import (
        build_research_links,
        normalize_hltv_dict,
        parse_hltv_text,
    )
    from app.journal import (
        append_entry,
        compute_summary,
        default_journal_path,
        load_entries,
        settle_entry,
    )
except ImportError:
    from betting_model import (  # type: ignore
        analyze_match,
        compute_team_elo_base,
        format_recommendation_card,
    )
    from cache_store import (  # type: ignore
        CacheStore,
        TTL_FACEIT_PROFILE,
        TTL_FACEIT_STATS,
        TTL_LIQUIPEDIA,
        default_cache_path,
    )
    from faceit_stats import (  # type: ignore
        enrich_players_faceit,
        normalize_map_name,
        summarize_team_faceit,
    )
    from hltv_data import (  # type: ignore
        build_research_links,
        normalize_hltv_dict,
        parse_hltv_text,
    )
    from journal import (  # type: ignore
        append_entry,
        compute_summary,
        default_journal_path,
        load_entries,
        settle_entry,
    )

FROZEN = getattr(sys, "frozen", False)  # собрано в .exe (PyInstaller) для Windows
APP_DIR = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(APP_DIR)
DEMO_FILE = os.path.join(APP_DIR, "demo_tournament.json")


def _results_dir():
    """Куда сохранять таблицы. Скачанная программа на macOS запускается из папки только для чтения,
    поэтому значок передаёт CS_ELO_RESULTS (~/Documents/CS Elo); .exe тоже пишет в Документы;
    иначе — results/ рядом с кодом."""
    env = os.environ.get("CS_ELO_RESULTS")
    if env:
        return env
    if FROZEN:
        return os.path.join(os.path.expanduser("~"), "Documents", "CS Elo")
    local = os.path.join(ROOT, "results")
    if os.access(ROOT, os.W_OK):
        return local
    return os.path.join(os.path.expanduser("~"), "Documents", "CS Elo")


RESULTS_DIR = _results_dir()
PORT = 8765
LP_UA = "cs-turnir-elo/0.2 (personal tournament Elo checker)"
BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
TTL_TOURNAMENT_PAGE = 3600  # 1 час для страницы турнира (составы могут обновляться)


class FetchError(Exception):
    pass


# ---------------------------------------------------------------- Кэш (SQLite + RAM)
_CACHE = None
_CACHE_PATH = None
_CACHE_LOCK = threading.Lock()
_USE_CACHE = True

_lp_cache = {}
_user_cache = {}
_search_cache = {}
_user_teams_cache = {}


def get_cache():
    """Возвращает потокобезопасный SQLite-кэш (автоматически учитывает смену CS_ELO_CACHE/RESULTS)."""
    global _CACHE, _CACHE_PATH
    if not _USE_CACHE:
        return None
    want_path = default_cache_path()
    with _CACHE_LOCK:
        if _CACHE is None or _CACHE_PATH != want_path:
            if _CACHE is not None:
                _CACHE.close()
            _CACHE = CacheStore(db_path=want_path)
            _CACHE_PATH = want_path
        return _CACHE


def clear_all_caches():
    """Очищает дисковый SQLite-кэш и словари в оперативной памяти."""
    _lp_cache.clear()
    _user_cache.clear()
    _search_cache.clear()
    _user_teams_cache.clear()
    cache = get_cache()
    if cache is None:
        # Даже если _USE_CACHE=False, очистим кэш на диске
        tmp = CacheStore(db_path=default_cache_path())
        try:
            return tmp.clear()
        finally:
            tmp.close()
    return cache.clear()


# ---------------------------------------------------------------- HTTP
def _urllib_get(url, ua, timeout, headers=None):
    """Запасной путь без curl (старые Windows)."""
    import gzip
    import urllib.error
    import urllib.request
    h = {"User-Agent": ua, "Accept-Encoding": "gzip"}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            code, data, enc = r.status, r.read(), r.headers.get("Content-Encoding")
    except urllib.error.HTTPError as e:
        code, data, enc = e.code, e.read(), e.headers.get("Content-Encoding")
    except Exception:  # noqa — сеть недоступна, таймаут
        return 0, ""
    if enc == "gzip":
        data = gzip.decompress(data)
    return code, data.decode("utf-8", "replace")


_NO_CURL = []


def http_get(url, ua, timeout=25, headers=None):
    if _NO_CURL:
        return _urllib_get(url, ua, timeout, headers)
    kw = {"creationflags": 0x08000000} if os.name == "nt" else {}  # без мигающих окон на Windows
    cmd = ["curl", "-s", "-L", "--compressed", "--max-time", str(timeout), "-A", ua]
    stdin = None
    if headers:
        # заголовки (в т.ч. ключ FACEIT) передаём через stdin, чтобы ключ не был виден в списке процессов
        cmd += ["-H", "@-"]
        stdin = "".join("%s: %s\n" % kv for kv in headers.items()).encode("utf-8")
    cmd += ["-w", "\n%{http_code}", url]
    try:
        r = subprocess.run(cmd, input=stdin, capture_output=True, **kw)
    except FileNotFoundError:
        _NO_CURL.append(1)
        return _urllib_get(url, ua, timeout, headers)
    out = r.stdout.decode("utf-8", "replace")
    body, _, code = out.rpartition("\n")
    try:
        return int(code), body
    except ValueError:
        return 0, body


_LP_LOCK = threading.Lock()
_last_lp = [0.0]


def lp_api(params, cache_ttl=TTL_LIQUIPEDIA):
    """Liquipedia API, не чаще 1 запроса в 2.2 секунды (их правило), с дисковым кэшем."""
    sorted_items = sorted((str(k), str(v)) for k, v in params.items())
    qs = urllib.parse.urlencode(sorted_items)
    cache_key = "lp:api:" + qs
    cache = get_cache() if cache_ttl else None
    if cache is not None:
        cached = cache.get(cache_key)
        if isinstance(cached, dict):
            return cached

    url = "https://liquipedia.net/counterstrike/api.php?" + qs
    code = 0
    for attempt in range(3):
        with _LP_LOCK:
            wait = 2.2 - (time.time() - _last_lp[0])
            if wait > 0:
                time.sleep(wait)
            code, body = http_get(url, LP_UA, 40)
            _last_lp[0] = time.time()
        if code == 200:
            try:
                parsed = json.loads(body)
                if isinstance(parsed, dict) and "error" not in parsed and cache is not None:
                    cache.set(cache_key, parsed, ttl_sec=cache_ttl)
                return parsed
            except ValueError:
                pass
        time.sleep(8 * (attempt + 1))
    raise FetchError("Liquipedia не ответила (код %s). Попробуйте через минуту." % code)


_FC_LOCK = threading.Lock()
_last_fc = [0.0]


def faceit_get(path, cache_ttl=None):
    """GET к публичному JSON FACEIT через потокобезопасный троттлер, ретраи и опц. кэш."""
    cache_key = "faceit:pub:" + path
    cache = get_cache() if cache_ttl else None
    if cache is not None:
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

    for attempt in range(3):
        with _FC_LOCK:
            wait = 0.35 - (time.time() - _last_fc[0])
            if wait > 0:
                time.sleep(wait)
            code, body = http_get("https://www.faceit.com" + path, BROWSER_UA, 15)
            _last_fc[0] = time.time()
        if code == 404:
            return None
        if code == 200:
            try:
                payload = json.loads(body).get("payload")
                if payload is not None and cache is not None:
                    cache.set(cache_key, payload, ttl_sec=cache_ttl)
                return payload
            except ValueError:
                pass
        if code in (400, 401, 403):
            return None
        if attempt < 2:
            time.sleep(20 * (attempt + 1))  # 429 / защита — ждём и пробуем ещё
    return None


# ---------------------------------------------------------------- официальный API FACEIT (по ключу)
KEY_FILE = os.path.join(os.path.expanduser("~"), "Documents", "CS Elo", "faceit_key.txt")


def faceit_key():
    """Ключ разработчика FACEIT: переменная FACEIT_API_KEY или файл Документы/CS Elo/faceit_key.txt.
    Ключ хранится только на этом компьютере и не попадает в код на GitHub."""
    k = os.environ.get("FACEIT_API_KEY", "").strip()
    if not k:
        try:
            with open(KEY_FILE, encoding="utf-8") as f:
                k = f.read().strip()
        except OSError:
            k = ""
    return k if re.fullmatch(r"[0-9a-fA-F-]{36}", k) else ""


def save_faceit_key(k):
    k = k.strip()
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", k):
        return "Ключ должен выглядеть как xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx (36 символов)."
    code = 0
    for _ in range(3):
        code, _ = http_get("https://open.faceit.com/data/v4/players?nickname=s1mple&game=cs2",
                           BROWSER_UA, 15, {"Authorization": "Bearer " + k})
        if code:
            break
    # Сохраняем, только если FACEIT явно принял ключ (200 — игрок есть, 404 — нет, но ключ узнан)
    if code in (400, 401, 403):
        return "FACEIT не принял ключ. Нужен серверный ключ (Server side) из developers.faceit.com."
    if code not in (200, 404):
        return "Не удалось проверить ключ (нет связи с FACEIT, код %s). Попробуйте ещё раз." % code
    os.makedirs(os.path.dirname(KEY_FILE), exist_ok=True)
    with open(KEY_FILE, "w", encoding="utf-8") as f:
        f.write(k)
    try:
        os.chmod(KEY_FILE, 0o600)
    except OSError:
        pass
    return ""


_DATA_LOCK = threading.Lock()
_last_data = [0.0]


def faceit_data(path, params=None, cache_ttl=None):
    """GET к open.faceit.com/data/v4 (только если есть ключ). Возвращает JSON или None."""
    k = faceit_key()
    if not k:
        return None
    qs = urllib.parse.urlencode(sorted(params.items())) if params else ""
    cache_key = "faceit:v4:" + path + ("?" + qs if qs else "")
    cache = get_cache() if cache_ttl else None
    if cache is not None:
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

    url = "https://open.faceit.com/data/v4" + path + ("?" + qs if qs else "")
    for attempt in range(3):
        with _DATA_LOCK:
            wait = 0.15 - (time.time() - _last_data[0])
            if wait > 0:
                time.sleep(wait)
            code, body = http_get(url, BROWSER_UA, 20, {"Authorization": "Bearer " + k, "Accept": "application/json"})
            _last_data[0] = time.time()
        if code == 200:
            try:
                parsed = json.loads(body)
                if cache is not None and parsed is not None:
                    cache.set(cache_key, parsed, ttl_sec=cache_ttl)
                return parsed
            except ValueError:
                return None
        if code in (400, 401, 403, 404):
            return None
        if attempt < 2:
            time.sleep(5 * (attempt + 1))  # 429 / сбой — ждём и повторяем
    return None


def faceit_search_ids(nick, limit=20, keep=5):
    """Настоящий поиск игроков по нику (как на сайте FACEIT) — только с ключом.
    Возвращает до keep самых похожих по нику, чтобы не запрашивать лишние профили."""
    if nick not in _search_cache:
        d = faceit_data(
            "/search/players",
            {"nickname": nick, "game": "cs2", "limit": str(limit)},
            cache_ttl=TTL_FACEIT_PROFILE,
        )
        items = [(nick_similar(nick, x.get("nickname")), x["player_id"])
                 for x in (d or {}).get("items", []) if x.get("player_id")]
        items = sorted((it for it in items if it[0] >= 0.6), key=lambda it: -it[0])
        _search_cache[nick] = [pid for _, pid in items[:keep]]
    return _search_cache[nick]


def pick_core_five(members, log, days=120):
    """По истории матчей выбираем 5 игроков, которые чаще всех играли вместе (за последние days дней).
    Возвращает множество faceit_id или None, если данных нет."""
    ids = {m["faceit_id"] for m in members if m.get("faceit_id")}
    since = time.time() - days * 86400
    together = {}  # match_id -> множество игроков состава в одной команде этого матча
    for m in members:
        d = faceit_data(
            "/players/%s/history" % m["faceit_id"],
            {"game": "cs2", "limit": "50"},
            cache_ttl=TTL_FACEIT_STATS,
        )
        for it in (d or {}).get("items", []):
            if (it.get("started_at") or 0) < since:
                continue
            for side in (it.get("teams") or {}).values():
                pl = {p.get("player_id") for p in side.get("players") or []} & ids
                if m["faceit_id"] in pl and len(pl) >= 2:
                    together[it.get("match_id")] = pl
    w = {}
    for pl in together.values():
        pl = sorted(pl)
        for i, a in enumerate(pl):
            for b in pl[i + 1:]:
                w[(a, b)] = w.get((a, b), 0) + 1
    if not w:
        return None, 0
    weight = lambda a, b: w.get((min(a, b), max(a, b)), 0)
    a, b = max(w, key=w.get)
    core = [a, b]
    while len(core) < 5:
        rest = [x for x in ids if x not in core]
        best = max(rest, key=lambda x: sum(weight(x, c) for c in core), default=None)
        if best is None or sum(weight(best, c) for c in core) == 0:
            break
        core.append(best)
    log("FACEIT: основной состав по %d совместным матчам: %d игроков" % (len(together), len(core)))
    return set(core), len(together)


# ---------------------------------------------------------------- Liquipedia
def liquipedia_page(url):
    u = urllib.parse.urlparse(url)
    q = urllib.parse.parse_qs(u.query)
    if "title" in q:
        return q["title"][0]
    m = re.match(r"/counterstrike/(.+)", u.path)
    if not m:
        raise FetchError("Это не ссылка на раздел Counter-Strike в Liquipedia.")
    return urllib.parse.unquote(m.group(1)).replace("_", " ")


LINK_RE = re.compile(r'<a\s[^>]*?href="([^"]*)"[^>]*?title="([^"]*)"[^>]*>(.*?)</a>', re.S)


def _text(s):
    return html.unescape(re.sub(r"<[^>]+>", "", s)).strip()


def _player_from_link(m):
    href, title, inner = m.group(1), html.unescape(m.group(2)), _text(m.group(3))
    page = None
    if "redlink=1" not in href:
        page = title.replace(" (page does not exist)", "")
    return {"name": inner or title, "page": page}


def _real_team(name):
    return bool(name) and not re.fullmatch(r"\?|tb[ad]|to be (announced|decided)", name.strip(), re.I)


def _add_team(teams, name, players):
    """Добавить карточку команды. Пустой состав допустим (найдём на FACEIT по названию);
    если команда уже есть без состава, а здесь состав есть — берём этот."""
    if not _real_team(name):
        return
    for t in teams:
        if t["name"] == name:
            if not t["players"] and players:
                t["players"] = players
            return
    teams.append({"name": name, "players": players})


def parse_participants(h):
    h = h.replace("&#95;", "_")
    teams = []
    # Новый формат карточек (2024+)
    for card in re.split(r'class="[^"]*\bteam-participant-card"', h)[1:]:
        m = re.search(r'<span class="name"[^>]*>(.*?)</span>', card, re.S)
        name = _text(m.group(1)) if m else "?"
        i = card.find('data-toggle-area-content="1"')
        region = card
        if i >= 0:
            j = card.find('data-toggle-area-content="', i + 10)
            region = card[i:j if j > 0 else len(card)]
        players = []
        for piece in region.split('team-participant-card__member"')[1:]:
            role = re.search(r'member-role[^"]*">(.*?)<', piece, re.S)
            if role and "coach" in role.group(1).lower():
                continue
            lm = LINK_RE.search(piece)
            if lm:
                players.append(_player_from_link(lm))
        _add_team(teams, name, players)
    if teams:
        return teams
    # Старый формат (teamcard) для турниров прошлых лет
    for card in re.split(r'<div class="teamcard[^"]*"', h)[1:]:
        m = re.search(r"<center>(.*?)</center>", card, re.S)
        name = _text(m.group(1)) if m else "?"
        t = re.search(r"<table.*?</table>", card, re.S)
        players = []
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", t.group(0) if t else "", re.S):
            th = re.search(r"<th[^>]*>(.*?)</th>", row, re.S)
            if not th or not _text(th.group(1)).isdigit():
                continue
            lm = LINK_RE.search(row[th.end():])
            if lm:
                players.append(_player_from_link(lm))
        _add_team(teams, name, players)
    return teams


def lp_contents(pages, log=None, what="страницы игроков"):
    """Исходный текст страниц Liquipedia по 50 за запрос: {запрошенное имя: (итоговое имя, текст)}."""
    out = {}
    todo = [p for p in dict.fromkeys(pages) if p and p not in _lp_cache]
    for i in range(0, len(todo), 50):
        batch = todo[i:i + 50]
        if log:
            log("Liquipedia: %s %d–%d из %d" % (what, i + 1, i + len(batch), len(todo)))
        d = lp_api({"action": "query", "prop": "revisions", "rvprop": "content", "rvslots": "main",
                    "format": "json", "formatversion": "2", "redirects": "1",
                    "titles": "|".join(batch)})
        q = d.get("query", {})
        alias = {}
        for n in q.get("normalized", []) + q.get("redirects", []):
            alias[n["from"]] = n["to"]
        content = {}
        for p in q.get("pages", []):
            revs = p.get("revisions")
            if revs:
                content[p["title"]] = revs[0]["slots"]["main"]["content"]
        for t in batch:
            final = t
            for _ in range(3):
                final = alias.get(final, final)
            _lp_cache[t] = (final if final in content else None, content.get(final, ""))
    for p in pages:
        if p:
            out[p] = _lp_cache[p]
    return out


def lp_faceit_refs(pages, log):
    """Из исходного текста страниц игроков берём |faceitdb=<id> и |faceit=<ник>."""
    refs = {}
    for t, (_, txt) in lp_contents(pages, log).items():
        u = re.search(r"\|\s*faceitdb\s*=\s*([0-9a-f-]{36})", txt, re.I)
        n = re.search(r"\|\s*faceit\s*=\s*([^\s|}]+)", txt, re.I)
        nick = n.group(1).rstrip("/").split("/")[-1] if n else None
        refs[t] = {"uuid": u.group(1) if u else None, "nick": nick}
    return refs


def faceit_user(uuid=None, nick=None):
    """Профиль FACEIT по ID или точному нику (с RAM и SQLite кэшем)."""
    key = ("id", uuid) if uuid else ("nick", (nick or "").lower())
    if key in _user_cache:
        return _user_cache[key]
    if uuid:
        p = faceit_get("/api/users/v1/users/" + urllib.parse.quote(str(uuid)), cache_ttl=TTL_FACEIT_PROFILE)
    else:
        p = faceit_get("/api/users/v1/nicknames/" + urllib.parse.quote(nick or ""), cache_ttl=TTL_FACEIT_PROFILE)
    _user_cache[key] = p
    if p:
        _user_cache[("id", p.get("id"))] = p
        _user_cache[("nick", (p.get("nickname") or "").lower())] = p
    return p


def _info(p, how):
    cs2 = (p.get("games") or {}).get("cs2") or {}
    return {"faceit_nick": p.get("nickname"), "elo": cs2.get("faceit_elo"),
            "level": cs2.get("skill_level"), "how": how,
            "faceit_id": p.get("id"), "friends": set(p.get("friends") or [])}


def faceit_lookup(ref):
    p, how = None, ""
    if ref.get("uuid"):
        p, how = faceit_user(uuid=ref["uuid"]), "liquipedia"
    if not p and ref.get("nick"):
        p, how = faceit_user(nick=ref["nick"]), "liquipedia"
    return _info(p, how) if p else None


# ---------------------------------------------------------------- поиск тех, кого нет на Liquipedia
_LEET = str.maketrans("103457$@", "ioeastsa")
_LATIN_FOLD = {
    "þ": "th", "ð": "d", "æ": "ae", "ø": "o", "œ": "oe",
    "ß": "ss", "ł": "l", "đ": "d", "ħ": "h", "ı": "i",
}
_TEAM_NOISE = {"esports", "esport", "gaming", "team", "club", "clan", "gg", "cs", "cs2"}


def _fold_latin(s):
    """Складывает латинскую диакритику и спецбуквы (ä→a, å→a, ó→o, þ→th, ø→o, æ→ae),
    не ломая кириллицу."""
    out = []
    for ch in (s or ""):
        low = ch.lower()
        if low in _LATIN_FOLD:
            out.append(_LATIN_FOLD[low])
            continue
        if "а" <= low <= "я" or low == "ё":
            out.append(low)
            continue
        decomp = unicodedata.normalize("NFKD", low)
        out.append("".join(c for c in decomp if not unicodedata.combining(c)))
    return "".join(out)


def norm_nick(s):
    s = _fold_latin(s).translate(_LEET)
    return re.sub(r"[^a-z0-9а-яё]", "", s)


def _team_core(s):
    """Ключевое имя команды без диакритики и типовых хвостов (.gg, esports, gaming, team)."""
    folded = _fold_latin(s)
    tokens = [t for t in re.split(r"[^a-z0-9а-яё]+", folded) if t]
    core = [t for t in tokens if t not in _TEAM_NOISE]
    if not core:
        core = tokens
    return norm_nick("".join(core))


def _team_name_score(want_name, cand_name, cand_nick=""):
    """Оценивает совпадение названия команды: 2 — точное/сильное, 1 — частичное, 0 — нет."""
    want_full = norm_nick(want_name)
    want_core = _team_core(want_name)
    cand_fulls = [norm_nick(cand_name), norm_nick(cand_nick)]
    cand_cores = [_team_core(cand_name), _team_core(cand_nick)]
    if want_full and want_full in cand_fulls:
        return 2
    if len(want_core) >= 3 and want_core in cand_cores:
        return 2
    if len(want_core) >= 4:
        for c in cand_cores:
            if len(c) >= 4 and (want_core in c or c in want_core):
                return 1
    return 0


def _team_query_variants(name):
    """Варианты поисковой строки для команды (оригинал, ASCII без диакритики, ядро без .gg/Esports)."""
    raw = (name or "").strip()
    out = []
    seen = set()

    def add(q):
        q = re.sub(r"\s+", " ", (q or "").strip())
        low = q.lower()
        if q and low not in seen:
            seen.add(low)
            out.append(q)

    add(raw)
    folded = re.sub(r"[^\w\s-]+", " ", _fold_latin(raw)).strip()
    add(folded)
    tokens = [t for t in re.split(r"[^a-z0-9а-яё]+", _fold_latin(raw)) if t]
    core_tokens = [t for t in tokens if t not in _TEAM_NOISE]
    if core_tokens and len("".join(core_tokens)) >= 3:
        add(" ".join(core_tokens))
    return out


def faceit_user_teams(pid, game="cs2", limit=50):
    """Команды игрока с вкладки «Команды» (Teams) его профиля на FACEIT.
    Работает через публичный JSON API FACEIT (даже без ключа), с RAM и SQLite кэшем."""
    if not pid:
        return []
    key = (str(pid), str(game or ""), int(limit))
    if key in _user_teams_cache:
        return _user_teams_cache[key]
    params = {"userId": str(pid), "limit": str(limit)}
    if game:
        params["game"] = str(game)
    payload = faceit_get(
        "/api/teams/v3/teams?" + urllib.parse.urlencode(params),
        cache_ttl=TTL_FACEIT_STATS,
    )
    teams = [t for t in (payload if isinstance(payload, list) else []) if isinstance(t, dict)]
    if game:
        teams = [t for t in teams if (t.get("game") or "").lower() == game.lower()]
    teams.sort(key=lambda t: t.get("updated_at") or "", reverse=True)
    _user_teams_cache[key] = teams
    return teams


def get_player_teams_payload(pid=None, nick=None):
    """Возвращает данные игрока и список его CS2-команд с вкладки Teams на FACEIT (для UI/API)."""
    user = None
    if pid:
        user = faceit_user(uuid=pid)
    if not user and nick:
        user = faceit_user(nick=nick)
    if not user and not pid:
        return None
    real_id = (user or {}).get("id") or pid
    real_nick = (user or {}).get("nickname") or nick or ""
    cs2 = ((user or {}).get("games") or {}).get("cs2") or {}
    teams_raw = faceit_user_teams(real_id, game="cs2", limit=50)
    teams_out = []
    for t in teams_raw:
        tid = t.get("id")
        if not tid:
            continue
        mids = t.get("members_ids") or []
        teams_out.append({
            "id": tid,
            "name": t.get("name") or tid,
            "nickname": t.get("nickname") or "",
            "members_count": len(mids),
            "updated_at": t.get("updated_at") or "",
            "url": "https://www.faceit.com/ru/teams/" + urllib.parse.quote(str(tid)),
        })
    return {
        "player": {
            "id": real_id,
            "nickname": real_nick,
            "elo": cs2.get("faceit_elo"),
            "level": cs2.get("skill_level"),
            "teams_url": (
                "https://www.faceit.com/ru/players/" + urllib.parse.quote(real_nick) + "/teams"
                if real_nick else ""
            ),
        },
        "teams": teams_out,
    }


def get_faceit_team_roster_payload(team_id, max_members=25):
    """Загружает состав и Elo участников конкретной FACEIT-команды по её ID (для UI/API)."""
    if not team_id:
        return None
    d = faceit_get(
        "/api/teams/v3/teams/" + urllib.parse.quote(str(team_id)),
        cache_ttl=TTL_FACEIT_STATS,
    )
    if not isinstance(d, dict):
        return None
    mids = list(d.get("members_ids") or [])
    total_members = len(mids)
    players = []
    for mid in mids[:max_members]:
        u = faceit_user(uuid=mid)
        if not u:
            continue
        info = _info(u, "вкладка команд FACEIT: «%s»" % (d.get("name") or ""))
        info.pop("friends", None)
        info["name"] = u.get("nickname") or mid
        info["verified"] = True
        players.append(info)
    players.sort(key=lambda p: (-(p.get("elo") or -1), (p.get("name") or "").lower()))
    elos = [p["elo"] for p in players if isinstance(p.get("elo"), int)]
    avg = round(sum(elos) / len(elos)) if elos else None
    elo_base = compute_team_elo_base(players)
    return {
        "id": d.get("id") or team_id,
        "name": d.get("name") or str(team_id),
        "nickname": d.get("nickname") or "",
        "updated_at": d.get("updated_at") or "",
        "url": "https://www.faceit.com/ru/teams/" + urllib.parse.quote(str(d.get("id") or team_id)),
        "total_members": total_members,
        "truncated": total_members > max_members,
        "avg": avg,
        "elo_eff": round(elo_base["elo_eff"]) if elo_base["elo_eff"] is not None else None,
        "players": players,
    }


def nick_similar(a, b):
    import difflib
    a, b = norm_nick(a), norm_nick(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if len(a) >= 3 and len(b) >= 3 and (a in b or b in a):
        return 0.9
    return difflib.SequenceMatcher(None, a, b).ratio()


def _linked(p, known, shared_member_ids=None):
    """Сколько уже найденных тиммейтов связано с этим аккаунтом дружбой или общей FACEIT-командой."""
    pid, friends = p.get("id"), set(p.get("friends") or [])
    cnt = sum(1 for k in known if pid in k["friends"] or k["faceit_id"] in friends)
    if not cnt and shared_member_ids and pid in shared_member_ids:
        cnt = 1
    return cnt


def _collect_player_teams_index(team_name, players, max_team_size=25):
    """Проверяет вкладку «Команды» (Teams) на FACEIT у найденных игроков (вкл. неподтверждённых)."""
    player_team_ids = {}   # pid -> set[tid]
    teams_by_id = {}       # tid -> team dict
    team_hits = {}         # tid -> set[pid]
    for p in players:
        pid = p.get("faceit_id")
        if not pid or pid in player_team_ids:
            continue
        tids = set()
        for t in faceit_user_teams(pid, game="cs2", limit=50):
            tid = t.get("id")
            mids = t.get("members_ids") or []
            if not tid or not mids or len(mids) > max_team_size:
                continue
            tids.add(tid)
            teams_by_id[tid] = t
            team_hits.setdefault(tid, set()).add(pid)
        player_team_ids[pid] = tids

    name_matched = [
        tid for tid, t in teams_by_id.items()
        if _team_name_score(team_name, t.get("name"), t.get("nickname")) >= 2
    ]
    name_matched.sort(
        key=lambda tid: (len(team_hits.get(tid, ())), teams_by_id[tid].get("updated_at") or ""),
        reverse=True,
    )
    name_matched_set = set(name_matched)
    shared = [tid for tid, hits in team_hits.items() if len(hits) >= 2]
    shared.sort(
        key=lambda tid: (
            tid in name_matched_set,
            len(team_hits.get(tid, ())),
            teams_by_id[tid].get("updated_at") or "",
        ),
        reverse=True,
    )
    return player_team_ids, teams_by_id, team_hits, name_matched, shared


def _record_matched_faceit_team(team, ft):
    if not ft or not ft.get("id") or team.get("faceit_team"):
        return
    cur = team.get("matched_faceit_team")
    new_score = _team_name_score(team["name"], ft.get("name"), ft.get("nickname"))
    if cur:
        cur_score = _team_name_score(team["name"], cur.get("name"), cur.get("nickname") or "")
        if new_score < cur_score:
            return
        if new_score == cur_score and (ft.get("updated_at") or "") <= (cur.get("updated_at") or ""):
            return
    team["matched_faceit_team"] = {
        "id": ft["id"],
        "name": ft.get("name") or ft["id"],
        "nickname": ft.get("nickname") or "",
        "members": len(ft.get("members_ids") or []),
        "updated_at": ft.get("updated_at") or "",
    }


def resolve_missing(team, log):
    """Ищем на FACEIT игроков без профиля. Засчитываем только тех, кто связан с командой
    (через вкладку команд FACEIT, общую команду или дружбу с тиммейтами)."""
    missing = [p for p in team["players"] if not counted(p) and not p.get("bench")]
    if not missing:
        return
    known = [p for p in team["players"] if p.get("faceit_id") and counted(p)]
    pending = [p for p in missing if p.get("faceit_id")]

    # Индексируем вкладку «Команды» (Teams) на FACEIT у уже найденных игроков (подтверждённых и кандидатов)
    check_players = known + pending
    player_team_ids, teams_by_id, team_hits, name_matched, shared = (
        _collect_player_teams_index(team["name"], check_players)
        if check_players else ({}, {}, {}, [], [])
    )
    if name_matched:
        _record_matched_faceit_team(team, teams_by_id[name_matched[0]])
    elif shared:
        _record_matched_faceit_team(team, teams_by_id[shared[0]])

    # Подтверждаем уже найденные, но неподтверждённые аккаунты:
    # 1) во вкладке Teams есть команда с названием команды турнира (напр. ballik → Vasteras Esport),
    # 2) общая CS2-команда на FACEIT с тиммейтом,
    # 3) дружба с тиммейтами на FACEIT.
    as_user = lambda p: {"id": p["faceit_id"], "friends": p.get("friends") or set()}
    for p in pending:
        pid = p["faceit_id"]
        ptids = player_team_ids.get(pid, set())
        others = known if known else [q for q in pending if q is not p]
        other_ids = {q["faceit_id"] for q in others if q.get("faceit_id")}

        matched_tid = next((tid for tid in name_matched if tid in ptids), None)
        if matched_tid:
            ft = teams_by_id[matched_tid]
            p["verified"] = True
            p["how"] = "вкладка команд FACEIT: «%s»" % (ft.get("name") or "")
            _record_matched_faceit_team(team, ft)
            continue

        shared_tid = next(
            (tid for tid in shared if tid in ptids and (team_hits.get(tid, set()) & other_ids)),
            None,
        )
        if shared_tid:
            ft = teams_by_id[shared_tid]
            p["verified"] = True
            p["how"] = "общая FACEIT-команда «%s»" % (ft.get("name") or "")
            _record_matched_faceit_team(team, ft)
            continue

        if _linked(as_user(p), others):
            p["verified"] = True
            how = re.sub(r",\s*(связь с командой не подтверждена|команда не совпала)", "", p.get("how") or "")
            p["how"] = how + ", связан с тиммейтами"

    known = [p for p in team["players"] if p.get("faceit_id") and counted(p)]
    missing = [p for p in team["players"] if not counted(p) and not p.get("bench")]
    if not missing:
        return
    used = {p["faceit_id"] for p in known}
    log("FACEIT: ищу без Liquipedia в «%s»: %s" % (team["name"], ", ".join(p["name"] for p in missing)))

    # 1) Составы FACEIT-команд с вкладки Teams игроков (самый точный источник для тиммейтов с другим ником)
    player_team_pool = []   # [(member_id, team_display_name)]
    seen_pt = set()
    relevant_tids = list(dict.fromkeys(name_matched + shared))
    for tid in relevant_tids:
        ft = teams_by_id[tid]
        ft_name = ft.get("name") or ""
        for mid in ft.get("members_ids") or []:
            if mid and mid not in used and mid not in seen_pt:
                seen_pt.add(mid)
                player_team_pool.append((mid, ft_name))

    # Множество всех участников небольших команд подтверждённых тиммейтов (для проверки связи)
    known_team_members = set()
    known_small_team_pool = []
    for k in known:
        for tid in player_team_ids.get(k["faceit_id"], set()):
            ft = teams_by_id.get(tid)
            if not ft:
                continue
            mids = ft.get("members_ids") or []
            known_team_members.update(mids)
            if len(mids) <= 12:
                for mid in mids:
                    if mid and mid not in used and mid not in seen_pt:
                        known_small_team_pool.append(mid)

    # 2) Друзья нескольких тиммейтов сразу + участники небольших команд подтверждённых игроков
    friend_pool = []
    if known:
        counts = {}
        for k in known:
            for f in k["friends"]:
                counts[f] = counts.get(f, 0) + 1
        need = 2 if len(known) >= 2 else 1
        common = sorted((f for f, c in counts.items() if c >= need and f not in used),
                        key=lambda f: -counts[f])[:40]
        friend_pool.extend(common)
    friend_pool.extend(known_small_team_pool)
    friend_pool = list(dict.fromkeys(friend_pool))

    # 3) Глобальный поиск FACEIT-команды по названию (с фоллбеком без диакритики и суффиксов .gg/Esports)
    global_team_pool = []
    seen_gt = set()
    if not player_team_pool:
        for q in _team_query_variants(team["name"]):
            found_teams = faceit_get(
                "/api/searcher/v1/teams?" + urllib.parse.urlencode({"query": q, "limit": "10"}),
                cache_ttl=TTL_FACEIT_STATS,
            )
            matched_here = False
            for t in found_teams if isinstance(found_teams, list) else []:
                mems = t.get("members") or []
                if t.get("game") == "cs2" and len(mems) <= 25 and _team_name_score(
                    team["name"], t.get("name"), t.get("nickname")
                ) >= 2:
                    matched_here = True
                    tname = t.get("name") or ""
                    for m in mems:
                        mid = m.get("id")
                        if mid and mid not in used and mid not in seen_gt:
                            seen_gt.add(mid)
                            global_team_pool.append((mid, tname))
            if matched_here:
                break

    for p in missing:
        best, best_score, how = None, 0.0, ""
        # 1) Участники подтверждённых/совпадающих FACEIT-команд со вкладки Teams
        for fid, ft_name in player_team_pool:
            c = faceit_user(uuid=fid)
            if not c or c.get("id") in used:
                continue
            s = nick_similar(p["name"], c.get("nickname"))
            if s >= 0.65 and 1.5 + s > best_score:
                best, best_score, how = c, 1.5 + s, "вкладка команд FACEIT: «%s»" % ft_name
        # 2) Точный ник на FACEIT
        exact = faceit_user(nick=p["name"])
        if exact and exact.get("id") not in used:
            if known and _linked(exact, known, known_team_members):
                if 2.0 > best_score:
                    best, best_score, how = exact, 2.0, "по нику, связан с тиммейтами"
            elif best_score < 0.5:
                best, best_score, how = exact, 0.5, "по нику, связь с командой не подтверждена"
        # 3) Настоящий поиск по нику (с ключом FACEIT): засчитываем, только если связан с тиммейтами
        if best_score < 2.0 and known and faceit_key():
            search_names = list(dict.fromkeys([p["name"], _fold_latin(p["name"])]))
            for sname in search_names:
                if not sname:
                    continue
                for sid in faceit_search_ids(sname):
                    if sid in used:
                        continue
                    c = faceit_user(uuid=sid)
                    if c and nick_similar(p["name"], c.get("nickname")) >= 0.6 and _linked(
                        c, known, known_team_members
                    ):
                        best, best_score, how = c, 2.0, "поиск FACEIT по нику, связан с тиммейтами"
                        break
                if best_score >= 2.0:
                    break
        # 4) Похожий ник в FACEIT-команде по названию и среди друзей/команд тиммейтов
        if best_score < 2.0:
            for fid, ft_name in global_team_pool:
                c = faceit_user(uuid=fid)
                if not c or c.get("id") in used:
                    continue
                s = nick_similar(p["name"], c.get("nickname"))
                if s >= 0.75 and 1.2 + s > best_score:
                    best, best_score, how = c, 1.2 + s, "FACEIT-команда «%s»" % ft_name
            for fid in friend_pool:
                c = faceit_user(uuid=fid)
                if not c or c.get("id") in used:
                    continue
                s = nick_similar(p["name"], c.get("nickname"))
                if s >= 0.75 and 1.0 + s > best_score:
                    best, best_score, how = c, 1.0 + s, "похожий ник среди друзей команды"
        if best:
            info = _info(best, how)
            info["verified"] = best_score >= 1.0
            p.update(info)
            p.pop("why", None)
            if info["verified"]:
                used.add(info["faceit_id"])
                known.append(info)


# ---------------------------------------------------------------- команда без ников: состав с FACEIT
def faceit_team_search(name):
    """Команды CS2 на FACEIT с этим названием (через троттлер/ретраи faceit_get и кэш).
    Если в названии есть диакритика (Västerås, Þór) или суффикс (.gg, Esports), пробует фоллбек."""
    out = []
    seen_ids = set()
    for q in _team_query_variants(name):
        payload = faceit_get(
            "/api/searcher/v1/teams?" + urllib.parse.urlencode({"query": q, "limit": "20"}),
            cache_ttl=TTL_FACEIT_STATS,
        )
        found = payload if isinstance(payload, list) else []
        for t in found:
            tid = t.get("id")
            if not tid or tid in seen_ids:
                continue
            if t.get("game") != "cs2" or len(t.get("members") or []) < 4:
                continue  # команды из 1–3 человек — чаще всего случайные «однофамильцы»
            score = _team_name_score(name, t.get("name"), t.get("nickname"))
            if score <= 0:
                continue
            seen_ids.add(tid)
            out.append((score, len(t.get("members") or []), t))
        if any(s >= 2 for s, _, _ in out):
            break
    out.sort(key=lambda x: (-x[0], -x[1]))
    return [t for _, _, t in out]


def faceit_team_fill(team, log):
    """Если ники игроков неизвестны — берём состав команды с таким названием на FACEIT."""
    log("FACEIT: ищу команду «%s»" % team["name"])
    cands = faceit_team_search(team["name"])
    if not cands:
        team["note"] = "команда с таким названием на FACEIT не найдена"
        return
    # Среди точных совпадений берём недавно обновлённую (живой состав), при равенстве — с большим составом
    detailed = []
    for t in cands[:4]:
        d = faceit_get(
            "/api/teams/v3/teams/" + urllib.parse.quote(str(t["id"])),
            cache_ttl=TTL_FACEIT_STATS,
        )
        if isinstance(d, dict):
            exact = _team_name_score(team["name"], d.get("name"), d.get("nickname")) >= 2
            detailed.append((exact, d.get("updated_at") or "", d))
    if not detailed:
        team["note"] = "FACEIT не отдал состав команды"
        return
    detailed.sort(key=lambda x: (x[0], x[1]), reverse=True)
    chosen = detailed[0][2]
    team["faceit_team"] = {"name": chosen.get("name"), "id": chosen["id"],
                           "alts": [{"name": d.get("name"), "id": d["id"], "n": len(d.get("members_ids") or [])}
                                    for _, _, d in detailed[1:]]}
    for mid in chosen.get("members_ids") or []:
        u = faceit_user(uuid=mid)
        if not u:
            continue
        info = _info(u, "состав FACEIT-команды «%s»" % chosen.get("name"))
        info.update(name=u.get("nickname") or mid, page=None, verified=True)
        team["players"].append(info)
    log("FACEIT: «%s» → команда «%s», игроков: %d" % (team["name"], chosen.get("name"), len(team["players"])))
    if len(team["players"]) > 5:
        if not faceit_key():
            team["faceit_team"]["core"] = "nokey"
        else:
            core, n = pick_core_five(team["players"], log)
            if core and len(core) >= 4:
                for p in team["players"]:
                    if p["faceit_id"] not in core:
                        p["bench"] = True
                        p["how"] = "запасной: в последних матчах с основным составом не играл"
                team["faceit_team"]["core"] = n
            else:
                team["faceit_team"]["core"] = "nodata"
    team["players"].sort(key=lambda p: (bool(p.get("bench")), -(p.get("elo") or 0)))


def hltv_to_liquipedia(url, log):
    """HLTV блокирует программы, поэтому ищем этот же турнир на Liquipedia по названию из ссылки."""
    m = re.search(r"/events/\d+/([^/?#]+)", url)
    if not m:
        raise FetchError("Нужна ссылка на турнир HLTV вида hltv.org/events/1234/название.")
    words = m.group(1).replace("-", " ")
    log("HLTV не пускает программы — ищу «%s» на Liquipedia" % words)
    d = lp_api({"action": "query", "list": "search", "srsearch": words, "srlimit": "30",
                "srnamespace": "0", "format": "json", "formatversion": "2"})
    want = set(words.lower().split())
    expand = {"iem": "intel extreme masters", "epl": "pro league", "esl": "esl"}
    best, best_score = None, 0.0
    for h in d.get("query", {}).get("search", []):
        title = h["title"]
        low = title.lower().replace("_", " ")
        if "/" not in title or re.search(r"matches|list of|results", low):
            continue  # страницы игроков, команд и списков не подходят
        if "qualifier" in low and "qualifier" not in want:
            continue
        score = sum(1 for w in want if w in low or (w in expand and expand[w] in low))
        score -= 0.5 * title.count("/")  # основная страница турнира лучше подстраниц
        if score > best_score:
            best, best_score = title, score
    if not best:
        raise FetchError("Не нашёл этот турнир на Liquipedia. Дайте ссылку с Liquipedia.")
    return best


# ---------------------------------------------------------------- основной сценарий
PASTE_HINT = ("Можно вставить в поле список команд текстом — например, скопировать блок "
              "«Teams attending» со страницы турнира на HLTV. По строке на команду: "
              "«Команда: игрок1, игрок2, игрок3, игрок4, игрок5». Если ники неизвестны — "
              "просто названия команд, по одному на строке: состав найдётся на FACEIT.")


def parse_roster_text(text):
    """Список команд текстом, по строке на команду:
      «Команда: игрок1, игрок2, …» (также через « - » / « — ») — ники известны;
      «Команда» (просто название) — ников нет, состав ищется на FACEIT по названию команды."""
    teams = []
    for raw in text.splitlines():
        line = re.sub(r"^\s*(\d+[.)]|[-*•])\s*", "", raw).strip().strip("*").strip()
        if not line:
            continue
        m = re.match(r"(.+?)\s*(?::|\s[-—–]\s)\s*(.*)$", line)
        name, rest = (m.group(1), m.group(2)) if m else (line, "")
        team = {"name": name.strip(" *:"), "players": []}
        for n in re.split(r"[,;]", rest):
            n = re.sub(r"^(and|plus)\s+", "", n.strip(" *"), flags=re.I).strip()
            if n and not re.search(r"\b(tba|tbd)\b|one\s+tba|^plus one", n, re.I):
                page = None if re.search(r"[#<>\[\]|{}]", n) else n  # такие символы ломают запрос к Liquipedia
                team["players"].append({"name": n, "page": page})
        if team["name"]:
            teams.append(team)
    return teams


def _mentions_team(txt, keys):
    """Упоминается ли команда на странице игрока: |team=…, {{TH|…|Команда}} — с нечётким сравнением
    («BC.Game» = «BC.Game Esports»)."""
    for k in keys:
        if k and re.search(r"[|=]\s*%s\s*(?:[|}\n]|$)" % re.escape(k), txt, re.I):
            return True
    names = re.findall(r"\|\s*team\d?\s*=\s*([^\n|}]+)", txt) + re.findall(r"\{\{TH\|[^|}]*\|([^|}]+)", txt)
    for n in names:
        a = norm_nick(n)
        for k in keys:
            b = norm_nick(k)
            if len(a) >= 3 and len(b) >= 3 and (a in b or b in a):
                return True
    return False


def fix_text_pages(teams, log):
    """Текстовый режим: страница Liquipedia, найденная по нику, может быть чужой (однофамилец).
    Оставляем её, только если на ней есть команда игрока; иначе пробуем «Ник (уточнение)»,
    а если не нашли — игрок ищется через FACEIT с проверкой по тиммейтам."""
    names = [t["name"] for t in teams]
    canon = {n: final for n, (final, _) in lp_contents(names, log, "страницы команд").items()}
    pages = [p["page"] for t in teams for p in t["players"] if p["page"]]
    contents = lp_contents(pages, log)
    for t in teams:
        keys = {t["name"], canon.get(t["name"]) or ""}
        for p in t["players"]:
            if not p["page"]:
                continue
            final, txt = contents.get(p["page"], (None, ""))
            if not final or _mentions_team(txt, keys):
                continue
            d = lp_api({"action": "query", "list": "prefixsearch", "pssearch": final + " (",
                        "pslimit": "10", "format": "json", "formatversion": "2"})
            alts = [x["title"] for x in d.get("query", {}).get("prefixsearch", [])]
            found = None
            for a, (afinal, atxt) in lp_contents(alts).items():
                if afinal and _mentions_team(atxt, keys):
                    found = a
                    break
            if found:
                log("Liquipedia: «%s» — нашёл страницу «%s»" % (p["name"], found))
                p["page"] = found
            else:
                log("Liquipedia: «%s» — команда на странице не совпала, проверю через FACEIT" % p["name"])
                p["lp_unsure"] = True


def run_tournament(url, log=print, enrich=True, use_cache=True):
    global _USE_CACHE
    prev_use_cache = _USE_CACHE
    _USE_CACHE = bool(use_cache)
    if not use_cache:
        _lp_cache.clear()
        _user_cache.clear()
        _search_cache.clear()
        _user_teams_cache.clear()
    try:
        url = url.strip()
        if url.lower() == "demo":
            log("Демо-режим: тестовые данные без интернета")
            with open(DEMO_FILE, encoding="utf-8") as f:
                demo = json.load(f)
            return finish(demo["title"], "demo", demo["teams"])

        if not url.lower().startswith("http"):
            teams = parse_roster_text(url)
            if not teams:
                raise FetchError("Не понял текст. " + PASTE_HINT)
            log("Список из текста: %d команд" % len(teams))
            fix_text_pages(teams, log)
            return lookup_teams(teams, "Список команд (вставлен текстом)", "text", log, enrich=enrich)

        host = urllib.parse.urlparse(url).netloc.lower()
        if "hltv.org" in host:
            page = hltv_to_liquipedia(url, log)
            log("Liquipedia: нашёл страницу «%s»" % page)
        elif "liquipedia.net" in host:
            page = liquipedia_page(url)
        else:
            raise FetchError("Нужна ссылка на турнир с liquipedia.net или hltv.org, список команд текстом "
                             "или слово demo.")

        log("Liquipedia: загружаю страницу турнира")
        d = lp_api(
            {"action": "parse", "page": page, "prop": "text", "format": "json", "redirects": "1"},
            cache_ttl=TTL_TOURNAMENT_PAGE,
        )
        if "error" in d:
            raise FetchError("Liquipedia: страница не найдена (%s)" % page)
        teams = parse_participants(d["parse"]["text"]["*"])
        if not teams:
            where = " (нашёл по ссылке HLTV: «%s»)" % d["parse"]["title"] if "hltv.org" in host else ""
            raise FetchError("На Liquipedia%s составы участников ещё не заполнены — так бывает до начала "
                             "турнира или если они на подстранице этапа. HLTV не пускает программы, "
                             "поэтому прочитать составы оттуда напрямую не получится. %s" % (where, PASTE_HINT))
        return lookup_teams(teams, d["parse"]["title"], url, log, enrich=enrich)
    finally:
        _USE_CACHE = prev_use_cache


def lookup_teams(teams, title, source, log, enrich=True):
    for t in teams:
        if not t["players"]:  # ники неизвестны — состав берём с FACEIT по названию команды
            faceit_team_fill(t, log)
    total = sum(len(t["players"]) for t in teams)
    log("Найдено команд: %d, игроков: %d" % (len(teams), total))

    refs = lp_faceit_refs([p["page"] for t in teams for p in t["players"]], log)
    n = 0
    for t in teams:
        for p in t["players"]:
            n += 1
            if p.get("faceit_id"):  # уже взят из состава FACEIT-команды
                continue
            log("FACEIT: %d из %d — %s" % (n, total, p["name"]))
            ref = refs.get(p["page"]) or {}
            r = faceit_lookup(ref) if p["page"] else None
            if r:
                p.update(r)
                if p.get("lp_unsure"):  # страница по нику, но с другой командой — нужна проверка
                    p["verified"] = False
                    p["how"] = "страница Liquipedia по нику, команда не совпала"
            else:
                p["elo"] = None
                if not p["page"]:
                    p["why"] = "нет страницы на Liquipedia"
                elif not ref.get("uuid") and not ref.get("nick"):
                    p["why"] = "на Liquipedia не указан FACEIT"
                else:
                    p["why"] = "FACEIT не отдал профиль"
    for t in teams:
        # Повторяем, пока находятся новые профили или подтверждения (друзья + вкладка команд FACEIT)
        for _ in range(4):
            before = (
                sum(1 for p in t["players"] if counted(p)),
                sum(1 for p in t["players"] if p.get("faceit_id") and not p.get("bench")),
            )
            resolve_missing(t, log)
            after = (
                sum(1 for p in t["players"] if counted(p)),
                sum(1 for p in t["players"] if p.get("faceit_id") and not p.get("bench")),
            )
            if after == before:
                break
    for t in teams:
        for p in t["players"]:
            if not isinstance(p.get("elo"), int) and p.get("why"):
                p["why"] += "; на FACEIT по нику и через тиммейтов не найден"

    api_key = faceit_key()
    if enrich and api_key:
        cache = get_cache()
        for t in teams:
            if any(p.get("faceit_id") and not p.get("bench") for p in t["players"]):
                log("FACEIT: карты и свежесть — %s" % t["name"])
                t["players"] = enrich_players_faceit(t["players"], api_key, cache=cache)

    return finish(title, source, teams)


def counted(p):
    """Идёт в среднее: эло есть, аккаунт подтверждён (Liquipedia или связь с тиммейтами) и это не запасной."""
    return isinstance(p.get("elo"), int) and p.get("verified", True) and not p.get("bench")


def finish(title, source, teams):
    for t in teams:
        elos = [p["elo"] for p in t["players"] if counted(p)]
        t["avg"] = round(sum(elos) / len(elos)) if elos else None
        for p in t["players"]:
            p.pop("friends", None)
        # Обогащение команды: Elo_eff (слабое звено), сводка FACEIT (карты/свежесть), ссылки HLTV/Bo3.gg
        elo_base = compute_team_elo_base(t["players"])
        t["elo_eff"] = round(elo_base["elo_eff"]) if elo_base["elo_eff"] is not None else None
        t["elo_eff_exact"] = elo_base["elo_eff"]
        t["elo_min"] = elo_base["elo_min"]
        t["elo_max"] = elo_base["elo_max"]
        t["weak_link_penalty"] = elo_base["weak_link_penalty"]
        t["found_count"] = elo_base["valid_count"]
        t["active_count"] = elo_base["active_count"]
        t["stale_60_count"] = elo_base["stale_60_count"]
        t["stale_90_count"] = elo_base["stale_90_count"]
        t["faceit_summary"] = summarize_team_faceit(t["players"])
        t["links"] = build_research_links(t["name"])

    teams.sort(key=lambda t: t["avg"] or -1, reverse=True)
    res = {"title": title, "source": source, "teams": teams,
           "date": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
           "found": sum(1 for t in teams for p in t["players"] if counted(p)),
           "unsure": sum(1 for t in teams for p in t["players"]
                         if isinstance(p.get("elo"), int) and not counted(p) and not p.get("bench")),
           "bench": sum(1 for t in teams for p in t["players"] if p.get("bench")),
           "total": sum(1 for t in teams for p in t["players"] if not p.get("bench"))}
    res["csv"] = save_csv(res)
    return res


def save_csv(res):
    results_dir = _results_dir()
    os.makedirs(results_dir, exist_ok=True)
    slug = re.sub(r"[^\w.-]+", "_", res["title"]).strip("_")[:60] or "tournament"
    base_name = "%s_%s" % (datetime.date.today().isoformat(), slug)
    path = os.path.join(results_dir, base_name + ".csv")
    if os.path.exists(path):
        ts_suffix = datetime.datetime.now().strftime("%H%M%S")
        path = os.path.join(results_dir, "%s_%s.csv" % (base_name, ts_suffix))
        idx = 2
        while os.path.exists(path):
            path = os.path.join(results_dir, "%s_%s_%d.csv" % (base_name, ts_suffix, idx))
            idx += 1
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["Команда", "Игрок", "Ник на FACEIT", "Elo", "Уровень", "Как найден",
                    "Учтён в среднем", "Среднее по команде", "Эфф. Elo"])
        for t in res["teams"]:
            if not t["players"]:
                w.writerow([t["name"], "", "", "не найдена", "", t.get("note") or "", "нет", "", ""])
            for p in t["players"]:
                w.writerow([t["name"], p["name"], p.get("faceit_nick") or "",
                            p["elo"] if p.get("elo") is not None else "не найден",
                            p.get("level") or "", HOW.get(p.get("how"), p.get("how") or ""),
                            "да" if counted(p) else "нет", t["avg"] or "", t.get("elo_eff") or ""])
    return path


HOW = {"liquipedia": "профиль указан на Liquipedia"}


def elo_text(p):
    if counted(p):
        return str(p["elo"])
    if isinstance(p.get("elo"), int):
        return "~%d" % p["elo"]  # найден по нику, но не подтверждён — в среднее не идёт
    return "?"


def text_table(res):
    lines = []
    for t in res["teams"]:
        if not t["players"]:
            lines.append("%s - %s" % (t["name"], t.get("note") or "игроки не найдены"))
            continue
        elos = " ".join(elo_text(p) for p in t["players"] if not p.get("bench"))
        extra = "  [состав FACEIT-команды «%s»]" % t["faceit_team"]["name"] if t.get("faceit_team") else ""
        bench = [str(p["elo"]) for p in t["players"] if p.get("bench") and isinstance(p.get("elo"), int)]
        if bench:
            extra += "  [запасные, не в среднем: %s]" % " ".join(bench)
        eff_txt = ""
        if t.get("elo_eff") and t.get("avg") and t["elo_eff"] != t["avg"]:
            eff_txt = " [эфф. %s]" % t["elo_eff"]
        lines.append("%s - %s (%s)%s%s" % (t["name"], elos, t["avg"] if t["avg"] else "?", eff_txt, extra))
    return "\n".join(lines)


# ---------------------------------------------------------------- Подготовка данных для анализа матча
def _parse_manual_players(raw):
    """Разбирает ручной список игроков: строки вида 'nick: 3200' или '3200, 3100, 2900'."""
    if isinstance(raw, list):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return []
    players = []
    text = raw.strip()
    lines = text.splitlines()
    if len(lines) == 1 and ":" not in text and ("," in text or ";" in text):
        parts = [x.strip() for x in re.split(r"[,;]", text) if x.strip()]
    else:
        parts = [ln.strip() for ln in lines if ln.strip()]
    for idx, line in enumerate(parts, 1):
        m = re.match(r"^(.+?)\s*[:=\-]\s*(\d{3,4})\b", line)
        if m:
            nick, elo = m.group(1).strip(), int(m.group(2))
            stale_m = re.search(r"stale\s*=\s*(\d+(?:\.\d+)?)", line, re.I)
            entry = {"name": nick, "nick": nick, "elo": elo, "verified": True}
            if stale_m:
                entry["stale_days"] = float(stale_m.group(1))
            players.append(entry)
        else:
            num_m = re.search(r"\b(\d{3,4})\b", line)
            if num_m:
                players.append({"name": "player_%d" % idx, "nick": "player_%d" % idx,
                                "elo": int(num_m.group(1)), "verified": True})
            elif line:
                players.append({"name": line, "nick": line, "elo": None, "verified": False})
    return players


def _prepare_team_input(team_raw):
    team = copy.deepcopy(team_raw) if isinstance(team_raw, dict) else {}
    team["name"] = str(team.get("name") or "").strip()
    team["players"] = _parse_manual_players(team.get("players"))

    hltv_text = team.pop("hltv_text", "")
    explicit_hltv = team.get("hltv") if isinstance(team.get("hltv"), dict) else {}
    ctx = dict(team.get("context")) if isinstance(team.get("context"), dict) else {}
    if "low_faceit_reliability" in team and "low_faceit_reliability" not in ctx:
        ctx["low_faceit_reliability"] = bool(team.pop("low_faceit_reliability"))
    elif "low_faceit_reliability" in ctx:
        ctx["low_faceit_reliability"] = bool(ctx["low_faceit_reliability"])
    if ctx:
        team["context"] = ctx

    parsed = parse_hltv_text(hltv_text) if isinstance(hltv_text, str) and hltv_text.strip() else None

    if parsed is not None or explicit_hltv:
        merged = dict(parsed) if parsed is not None else {}
        norm_explicit = normalize_hltv_dict(explicit_hltv) if explicit_hltv else {}

        for key in ("rank", "avg_rating", "matches_together", "source_url"):
            if key in explicit_hltv and norm_explicit.get(key) not in (None, ""):
                merged[key] = norm_explicit[key]
        if "recent_form" in explicit_hltv and norm_explicit.get("recent_form"):
            merged["recent_form"] = norm_explicit["recent_form"]
        if "maps" in explicit_hltv and norm_explicit.get("maps"):
            m_maps = dict(merged.get("maps") or {})
            m_maps.update(norm_explicit["maps"])
            merged["maps"] = m_maps

        # standin_info: не перезатираем context.standin_info значением "none" по умолчанию
        exp_standin = explicit_hltv.get("standin_info")
        if exp_standin and str(exp_standin).strip().lower() != "auto":
            merged["standin_info"] = norm_explicit["standin_info"]
        elif parsed is not None and parsed.get("standin_info") != "none":
            merged["standin_info"] = parsed["standin_info"]
        elif "standin_info" in ctx and ctx.get("standin_info"):
            merged.pop("standin_info", None)

        team["hltv"] = merged

    return team


def prepare_match_input(payload):
    """Нормализует вход анализа матча (включая hltv_text, expected_maps и ручные составы)."""
    data = copy.deepcopy(payload) if isinstance(payload, dict) else {}
    raw_maps = data.get("expected_maps")
    if isinstance(raw_maps, str):
        raw_maps = [m.strip() for m in re.split(r"[,;\n]", raw_maps) if m.strip()]
    if isinstance(raw_maps, list):
        data["expected_maps"] = [normalize_map_name(str(m)) for m in raw_maps if normalize_map_name(str(m))]
    else:
        data["expected_maps"] = []

    data["team_a"] = _prepare_team_input(data.get("team_a"))
    data["team_b"] = _prepare_team_input(data.get("team_b"))
    if not data["team_a"].get("name"):
        data["team_a"]["name"] = "Team A"
    if not data["team_b"].get("name"):
        data["team_b"]["name"] = "Team B"
    return data


def run_match_analysis(payload):
    """Подготавливает вход, запускает betting_model.analyze_match и добавляет текстовую карточку."""
    prepared = prepare_match_input(payload)
    res = analyze_match(prepared)
    res["card"] = format_recommendation_card(res)
    return res


def format_journal_summary_text(summary, path=None):
    lines = [
        "СВОДКА ЖУРНАЛА СТАВОК",
        "• Всего записей: %d (ставок: %d, пропусков: %d)" % (
            summary["total_entries"], summary["total_bets"], summary["total_skips"]),
        "• Рассчитано ставок: %d (ожидают исхода: %d) — W: %d / L: %d / V: %d" % (
            summary["settled_bets"], summary["pending_bets"],
            summary["wins"], summary["losses"], summary["voids"]),
        "• Винрейт: %s" % ("%.1f%%" % summary["winrate_pct"] if summary["winrate_pct"] is not None else "н/д"),
        "• PnL: %+.2f%% банка (проставлено %.2f%%) | ROI: %s" % (
            summary["total_pnl_pct"], summary["total_staked_pct"],
            "%+.2f%%" % summary["roi_pct"] if summary["roi_pct"] is not None else "н/д"),
        "• Средний CLV: %s" % ("%+.2f%%" % summary["avg_clv_pct"] if summary["avg_clv_pct"] is not None else "н/д"),
        "• Аудит пропусков: зашло %d, не зашло %d" % (summary["skip_wins"], summary["skip_losses"]),
    ]
    if path:
        lines.append("• Файл журнала: %s" % path)
    return "\n".join(lines)


# ---------------------------------------------------------------- веб-страница (3 вкладки + JSON API)
JOB = {"state": "idle", "log": [], "result": None, "error": None, "url": ""}
JOB_LOCK = threading.Lock()

CSS = r"""
:root{--bg:#f5f6f8;--card:#fff;--fg:#1b1f24;--mut:#616b76;--line:#dfe3e8;--acc:#ff5500;--lo:#fdeeee;--ok:#e9f7ef;--okfg:#137333;--warn:#fef7e0;--warnfg:#9a6700;--errfg:#b42318;--chip:#eef1f4}
@media (prefers-color-scheme:dark){:root{--bg:#121417;--card:#1b1e23;--fg:#e8eaed;--mut:#9aa0a6;--line:#2d323a;--lo:#3a1d1d;--ok:#163120;--okfg:#7ee787;--warn:#342a12;--warnfg:#f2cc60;--errfg:#ff7b72;--chip:#262b33}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 -apple-system,system-ui,sans-serif}
main{max-width:1120px;margin:0 auto;padding:18px 16px 36px}
h1{font-size:21px;margin:0 0 6px}h2{font-size:18px;margin:14px 0 8px}h3{font-size:15px;margin:12px 0 6px}
.mut{color:var(--mut)}.small{font-size:12px}
.tabs{display:flex;gap:6px;border-bottom:1px solid var(--line);margin:10px 0 16px;flex-wrap:wrap}
.tab-btn{padding:10px 16px;border:0;border-bottom:2px solid transparent;background:transparent;color:var(--mut);font-weight:600;cursor:pointer;font-size:14px;border-radius:6px 6px 0 0}
.tab-btn:hover{color:var(--fg);background:var(--chip)}
.tab-btn.active{color:var(--acc);border-bottom-color:var(--acc);background:var(--card)}
.tab-pane{display:none}.tab-pane.active{display:block}
form.inline-form{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0;align-items:flex-start}
textarea,input[type=text],input[type=number],select{padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--fg);font:14px/1.4 -apple-system,system-ui,sans-serif}
textarea{width:100%;resize:vertical}
button,.btn{padding:9px 15px;border:0;border-radius:8px;background:var(--acc);color:#fff;font-weight:600;cursor:pointer;text-decoration:none;font-size:14px;display:inline-flex;align-items:center;gap:6px}
button:hover,.btn:hover{opacity:.92}
.ghost{background:transparent;color:var(--fg);border:1px solid var(--line)}
.btn-sm{padding:4px 9px;font-size:12px;border-radius:6px}
.btn-xs{padding:1px 6px;font-size:11px;border-radius:5px;font-weight:500;margin-left:5px}
.pt-row td{padding:0 0 8px 0!important;border-bottom:1px solid var(--line)}
.pt-box{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:8px 10px;margin-top:4px;font-size:12px}
.pt-item{padding:6px 0;border-top:1px solid var(--line)}
.pt-item:first-of-type{border-top:0}
.pt-roster{margin-top:6px;padding:6px 8px;background:var(--card);border:1px solid var(--line);border-radius:6px}
.btn-ok{background:#188038}.btn-loss{background:#c5221f}.btn-void{background:#5f6368}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px}
.two-col{display:grid;grid-template-columns:repeat(auto-fit,minmax(330px,1fr));gap:14px}
.kpi-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin:12px 0}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 12px}
.kpi .val{font-size:20px;font-weight:700;margin-top:2px;font-variant-numeric:tabular-nums}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:13px 15px;margin:12px 0}
.grid .card,.two-col .card{margin:0}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:6px 6px;border-bottom:1px solid var(--line);vertical-align:top}
tr:last-child td{border-bottom:0}th{font-size:13px;color:var(--mut);font-weight:600}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.miss{color:var(--mut)}
pre{white-space:pre-wrap;background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px;font-size:13px;overflow-x:auto}
.err{background:var(--lo);color:var(--errfg);border-color:transparent}
.banner{padding:12px 15px;border-radius:10px;font-weight:700;font-size:16px;margin-bottom:12px}
.banner.BET{background:var(--ok);color:var(--okfg)}
.banner.HALF_BET,.banner.WAIT_VETO{background:var(--warn);color:var(--warnfg)}
.banner.SKIP{background:var(--lo);color:var(--errfg)}
.badge{display:inline-block;padding:2px 6px;border-radius:5px;font-size:11px;font-weight:600;background:var(--chip);color:var(--fg)}
.badge.warn{background:var(--warn);color:var(--warnfg)}.badge.err{background:var(--lo);color:var(--errfg)}.badge.ok{background:var(--ok);color:var(--okfg)}
td a{color:inherit;text-decoration:none}td a:hover{text-decoration:underline}
.ext-links{display:flex;gap:8px;flex-wrap:wrap;align-items:center;font-size:12px;margin-top:4px}
.ext-links a{color:var(--acc);text-decoration:none}.ext-links a:hover{text-decoration:underline}
.tag{font-size:11px;color:var(--mut)}.tag.warn{color:var(--warnfg)}
.lvl{display:inline-block;min-width:20px;text-align:center;border-radius:4px;background:var(--line);font-size:11px;margin-left:5px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.field{margin-bottom:10px}.field label{display:block;font-size:12px;color:var(--mut);margin-bottom:3px;font-weight:600}
.chips{display:flex;gap:5px;flex-wrap:wrap;margin-top:6px}
.chip{padding:3px 8px;border-radius:14px;background:var(--chip);border:1px solid var(--line);color:var(--fg);font-size:12px;cursor:pointer}
.chip:hover{border-color:var(--acc)}
.table-wrap{overflow-x:auto}
.bk-in{width:78px;text-align:right}
.toolbar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;justify-content:space-between;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 12px;margin:12px 0}
.check-row{display:flex;gap:14px;flex-wrap:wrap;align-items:center;font-size:13px;margin:4px 0}
"""


def page(body, refresh=False):
    meta = '<meta http-equiv="refresh" content="2">' if refresh else ""
    return ('<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" '
            'content="width=device-width,initial-scale=1">%s<title>CS2 Elo & Анализ ставок</title>'
            '<style>%s</style></head><body><main>%s</main><script>%s</script></body></html>'
            % (meta, CSS, body, APP_JS)).encode("utf-8")


def _key_form():
    return ('<form method="post" action="/key" class="inline-form" style="margin:6px 0">'
            '<textarea name="key" rows="1" style="flex:1" '
            'placeholder="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"></textarea>'
            '<button>Сохранить ключ</button></form>')


def key_html(msg=""):
    if faceit_key() and not msg:
        return ('<details class="mut" style="margin:4px 0 12px"><summary>Ключ FACEIT подключён ✓</summary>'
                '<p class="small">Используется поиск по нику, выделение основной пятёрки, загрузка карт и свежести '
                'матчей FACEIT. Ключ хранится только на этом компьютере: %s</p>%s</details>'
                % (html.escape(KEY_FILE), _key_form()))
    return ('<details class="mut" style="margin:4px 0 12px"%s><summary>Ключ FACEIT (необязательно, но находит больше игроков и карты)</summary>'
            '%s<p class="small">С бесплатным ключом разработчика приложение ищет игроков по нику как сайт FACEIT, '
            'выделяет основную пятёрку и загружает карты/активность CS2. Ключ: developers.faceit.com → API Keys → '
            '<b>Server side</b>. Хранится только локально.</p>%s</details>' % (
                " open" if msg else "",
                ('<div class="card err">%s</div>' % html.escape(msg)) if msg else "",
                _key_form(),
            ))


def form_html(value="", key_msg=""):
    has_key = bool(faceit_key())
    enrich_chk = (
        '<label><input type="checkbox" name="enrich" value="1" checked> Карты и свежесть FACEIT</label>'
        if has_key else ""
    )
    player_teams_box = (
        '<details class="mut" style="margin:0 0 12px">'
        '<summary>Проверить команды игрока на FACEIT (вкладка Teams по нику)</summary>'
        '<div class="inline-form" style="margin:6px 0;display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
        '<input type="text" id="pt-manual-nick" style="flex:1;min-width:200px" '
        'placeholder="Ник на FACEIT (например: ballik)" onkeydown="if(event.key===\'Enter\'){event.preventDefault();lookupManualPlayerTeams();}">'
        '<button type="button" class="btn-sm" onclick="lookupManualPlayerTeams()">Показать команды</button>'
        '</div>'
        '<div id="pt-manual-out"></div>'
        '</details>'
    )
    return (
        '<h1>FACEIT Elo участников турнира CS2</h1>'
        '<div class="mut">Вставьте ссылку на турнир с Liquipedia или HLTV — или список команд текстом, '
        'по строке на команду: <b>Команда: игрок1, игрок2, …</b> Если ники неизвестны — просто <b>название команды</b>: '
        'состав найдётся на FACEIT. Для проверки без интернета — слово <b>demo</b>.</div>'
        '<form method="post" action="/run" class="inline-form">'
        '<textarea name="url" rows="3" style="flex:1;min-width:260px" autofocus '
        'placeholder="https://liquipedia.net/counterstrike/...&#10;или&#10;Natus Vincere: Aleksib, iM, b1t, w0nderful, makazze">%s</textarea>'
        '<div style="display:flex;flex-direction:column;gap:6px">'
        '<button>Проверить</button>'
        '<div class="check-row small mut">%s<label><input type="checkbox" name="nocache" value="1"> Без кэша</label></div>'
        '</div></form>' % (html.escape(value), enrich_chk)
    ) + key_html(key_msg) + player_teams_box


def result_html(res):
    e = html.escape
    cards = []
    team_opts = []
    for idx, t in enumerate(res["teams"]):
        team_opts.append('<option value="%d">%s (%s)</option>' % (
            idx, e(t["name"]), ("эфф. %s" % t["elo_eff"]) if t.get("elo_eff") else "—"))
        cells = []
        for p in t["players"]:
            if isinstance(p.get("elo"), int):
                nick = p.get("faceit_nick") or ""
                link = "https://www.faceit.com/ru/players/" + urllib.parse.quote(nick)
                alt = (' <span class="mut">(%s)</span>' % e(nick)) if nick and nick.lower() != p["name"].lower() else ""
                lvl = '<span class="lvl">%s</span>' % p["level"] if p.get("level") else ""
                badges = []
                stale = p.get("stale_days")
                if isinstance(stale, (int, float)) and stale > 90:
                    badges.append('<span class="badge err">не играл %dд</span>' % int(round(stale)))
                elif isinstance(stale, (int, float)) and stale > 60:
                    badges.append('<span class="badge warn">не играл %dд</span>' % int(round(stale)))
                tag = ""
                if p.get("how") and p["how"] != "liquipedia":
                    warn = not counted(p) and not p.get("bench")
                    tag = '<div class="tag%s">%s</div>' % (" warn" if warn else "", e(
                        p["how"] + ("" if counted(p) else " — в среднее не входит")))
                elo = ("%d" if counted(p) or p.get("bench") else "~%d") % p["elo"]
                badge_html = (" " + " ".join(badges)) if badges else ""
                pid = p.get("faceit_id") or ""
                teams_btn = ""
                pt_row = ""
                if pid or nick:
                    teams_btn = (
                        '<button type="button" class="ghost btn-xs" title="Показать команды игрока с вкладки Teams на FACEIT" '
                        'data-pid="%s" data-nick="%s" onclick="togglePlayerTeams(this)">Команды</button>'
                        % (e(pid, quote=True), e(nick, quote=True))
                    )
                    pt_row = '<tr class="pt-row" style="display:none"><td colspan=2></td></tr>'
                cells.append('<tr%s><td><a href="%s" target="_blank">%s</a>%s%s%s%s</td><td class=n>%s%s</td></tr>%s' % (
                    ' class="miss"' if p.get("bench") else "", e(link), e(p["name"]), alt, teams_btn, badge_html, tag, elo, lvl, pt_row))
            else:
                why = (' <span class="mut" title="%s">ⓘ</span>' % e(p["why"])) if p.get("why") else ""
                cells.append('<tr class="miss"><td>%s</td><td class=n>не найден%s</td></tr>' % (e(p["name"]), why))

        src = ""
        ft = t.get("faceit_team")
        mft = t.get("matched_faceit_team")
        if ft:
            tlink = lambda x: '<a href="https://www.faceit.com/ru/teams/%s" target="_blank">%s</a>' % (e(x["id"]), e(x["name"]))
            core = ft.get("core")
            if isinstance(core, int):
                note = "основная пятёрка — по %d совместным матчам за 4 месяца, остальные — запасные" % core
            elif core == "nokey":
                note = "в среднем весь состав, включая запасных — подключите ключ FACEIT, чтобы считать основную пятёрку"
            elif core == "nodata":
                note = "совместных матчей не нашлось — в среднем весь состав"
            else:
                note = ""
            src = "состав с FACEIT: " + tlink(ft) + ("; " + note if note else "")
            if ft["alts"]:
                src += "; ещё с таким названием: " + ", ".join(
                    "%s (%d)" % (tlink(a), a["n"]) for a in ft["alts"])
        elif mft:
            src = ('FACEIT-команда (через вкладку команд): '
                   '<a href="https://www.faceit.com/ru/teams/%s" target="_blank">%s ↗</a> (%d игр.)'
                   % (e(mft["id"]), e(mft["name"]), mft.get("members") or 0))
        elif t.get("note"):
            src = e(t["note"])
        if src:
            src = '<tr><td colspan=2 class="tag">%s</td></tr>' % src

        links = t.get("links") or build_research_links(t["name"])
        avg_str = ("сред. %s" % t["avg"]) if t["avg"] else "—"
        eff_str = ""
        if t.get("elo_eff"):
            pen = t.get("weak_link_penalty") or 0
            tip = (' title="Штраф за слабое звено: −%.0f Elo"' % pen) if pen > 0 else ""
            eff_str = '<div class="tag"%s>эфф. <b>%s</b></div>' % (tip, t["elo_eff"])

        links_row = (
            '<tr><td colspan=2><div class="ext-links">'
            '<a href="%s" target="_blank">HLTV ↗</a>'
            '<a href="%s" target="_blank">Bo3.gg ↗</a>'
            '<a href="%s" target="_blank">Liquipedia ↗</a>'
            '<span style="margin-left:auto;display:flex;gap:4px">'
            '<button type="button" class="ghost btn-sm" onclick="quickPickTeam(%d,\'a\')">→ A</button>'
            '<button type="button" class="ghost btn-sm" onclick="quickPickTeam(%d,\'b\')">→ B</button>'
            '</span></div></td></tr>' % (
                e(links["hltv"]), e(links["bo3"]), e(links["liquipedia"]), idx, idx
            )
        )
        cards.append('<div class="card"><table><tr><th>%s</th><th class=n>%s%s</th></tr>%s%s%s</table></div>' % (
            e(t["name"]), avg_str, eff_str, links_row, src, "".join(cells)))

    unsure = (" · ещё %d найдено только по нику (~, в среднее не входят)" % res["unsure"]) if res.get("unsure") else ""
    if res.get("bench"):
        unsure += " · запасных: %d (в среднее не входят)" % res["bench"]

    opts_a = "".join(team_opts)
    opts_b = ""
    if len(res["teams"]) > 1:
        opts_b = "".join(
            '<option value="%d"%s>%s (%s)</option>' % (
                idx, ' selected' if idx == 1 else '', e(t["name"]),
                ("эфф. %s" % t["elo_eff"]) if t.get("elo_eff") else "—",
            )
            for idx, t in enumerate(res["teams"])
        )
    else:
        opts_b = opts_a

    toolbar = (
        '<div class="toolbar">'
        '<div class="row">'
        '<a class="btn ghost btn-sm" href="/api/tournament/json?download=1">⬇ Скачать JSON</a>'
        '</div>'
        '<div class="row">'
        '<span class="small mut">В анализ матча:</span>'
        '<select id="pick-team-a">%s</select>'
        '<span class="mut">vs</span>'
        '<select id="pick-team-b">%s</select>'
        '<button type="button" class="btn-sm" onclick="sendPickedTeams()">Отправить 2 команды в анализ →</button>'
        '</div></div>' % (opts_a, opts_b)
    )

    return ('<h2>%s</h2><div class="mut small">Эло найдено у %d из %d игроков%s · %s · CSV: %s</div>'
            '%s'
            '<div class="grid" style="margin-top:12px">%s</div>'
            '<h3>Коротко (можно скопировать)</h3><pre>%s</pre>' % (
                e(res["title"]), res["found"], res["total"], unsure, e(res["date"]),
                e(res["csv"].replace(os.path.expanduser("~"), "~", 1)),
                toolbar, "".join(cards), e(text_table(res))))


ANALYZE_TAB_HTML = r"""
<h2>Анализ матча и рекомендация по ставке</h2>
<div class="mut small">Считает эффективное FACEIT Elo (слабое звено + звезда), статистику HLTV (рейтинг, ранг, форма, маппул), контекст, сравнивает кэфы российских БК и прогоняет через чек-лист Скептика.</div>

<div class="card">
  <div class="row" style="justify-content:space-between;margin-bottom:10px">
    <div class="row">
      <div class="field" style="margin:0"><label>Турнир</label><input type="text" id="an-tournament" placeholder="Например: CCT Season 2 Europe" style="width:240px"></div>
      <div class="field" style="margin:0"><label>Формат</label>
        <select id="an-format"><option value="BO3">BO3</option><option value="BO1">BO1</option></select>
      </div>
      <div class="field" style="margin:0"><label>Режим банка</label>
        <select id="an-bankroll">
          <option value="calibration">Калибровка (флэт 1–1.5%)</option>
          <option value="kelly">Дробный Келли (0.25x, до 3%)</option>
        </select>
      </div>
    </div>
    <div id="an-tourney-loader" class="row" style="display:none">
      <select id="an-load-a"></select>
      <span class="mut">vs</span>
      <select id="an-load-b"></select>
      <button type="button" class="ghost btn-sm" onclick="loadFromAnalyzeDropdowns()">Подставить из турнира</button>
    </div>
  </div>

  <div class="field">
    <label>Ожидаемые карты (необязательно, через запятую — для BO3 можно 3 карты после вето)</label>
    <input type="text" id="an-maps" placeholder="mirage, inferno, ancient" style="width:100%">
    <div class="chips">
      <button type="button" class="chip" onclick="toggleMapChip('mirage')">mirage</button>
      <button type="button" class="chip" onclick="toggleMapChip('inferno')">inferno</button>
      <button type="button" class="chip" onclick="toggleMapChip('nuke')">nuke</button>
      <button type="button" class="chip" onclick="toggleMapChip('ancient')">ancient</button>
      <button type="button" class="chip" onclick="toggleMapChip('anubis')">anubis</button>
      <button type="button" class="chip" onclick="toggleMapChip('dust2')">dust2</button>
      <button type="button" class="chip" onclick="toggleMapChip('train')">train</button>
      <button type="button" class="chip" onclick="toggleMapChip('overpass')">overpass</button>
      <button type="button" class="chip" onclick="toggleMapChip('vertigo')">vertigo</button>
    </div>
  </div>

  <div class="check-row">
    <label><input type="checkbox" id="an-lineups" checked> Составы подтверждены</label>
    <label><input type="checkbox" id="an-suspicious"> Сомнительный турнир (высокий риск 322)</label>
  </div>
</div>

<div class="two-col">
  <div class="card">
    <div class="row" style="justify-content:space-between;margin-bottom:6px">
      <h3 style="margin:0">Команда A</h3>
      <div class="ext-links" id="an-links-a"></div>
    </div>
    <div class="field"><label>Название команды</label><input type="text" id="an-name-a" style="width:100%" placeholder="Например: B8" oninput="updateTeamLinks('a')"></div>
    <div class="field"><label>Состав и FACEIT Elo (по строке: Ник: Elo)</label>
      <textarea id="an-players-a" rows="5" placeholder="npl: 4710&#10;esenthial: 3422&#10;headtr1ck: 3551&#10;alex666: 3527&#10;kensizor: 3990"></textarea>
    </div>
    <div class="field">
      <div class="row" style="justify-content:space-between"><label style="margin:0">Статистика HLTV (копипаст со страницы или заметка)</label>
        <button type="button" class="ghost btn-sm" onclick="previewHltv('a')">Распарсить HLTV</button>
      </div>
      <textarea id="an-hltv-a" rows="4" placeholder="rank #45, rating 1.09, form WWLWW, mirage 67% (12), ancient 58% (10)"></textarea>
      <div class="small mut" style="margin-top:3px">Если ранга HLTV нет (unranked), модель учтёт это автоматически (~#200) против команды с рангом.</div>
      <div id="an-hltv-preview-a" class="small mut" style="margin-top:4px"></div>
    </div>
    <div class="row">
      <div class="field" style="flex:1;min-width:130px"><label>Стендин</label>
        <select id="an-standin-a" style="width:100%">
          <option value="auto">Авто (из текста HLTV)</option>
          <option value="none">Без замен</option>
          <option value="rifle">Рифлер (−60 Elo)</option>
          <option value="igl_or_awp">IGL / AWP (−120 Elo)</option>
          <option value="unknown">Неизвестный (ПРОПУСК)</option>
        </select>
      </div>
      <div class="field" style="width:110px"><label>Матчей вместе</label><input type="number" id="an-together-a" min="0" placeholder="авто" style="width:100%"></div>
    </div>
    <div class="row">
      <div class="field" style="flex:1"><label>Пинг / регион</label>
        <select id="an-ping-a" style="width:100%">
          <option value="0">Нейтрально (0)</option>
          <option value="1">Преимущество (+1)</option>
          <option value="-1">Хуже соперника (−1)</option>
        </select>
      </div>
      <div class="field" style="flex:1"><label>Мотивация</label>
        <select id="an-mot-a" style="width:100%">
          <option value="normal">Обычная</option>
          <option value="high">Высокая</option>
          <option value="low">Низкая (−60 / стоп)</option>
        </select>
      </div>
    </div>
    <div style="display:flex;flex-direction:column;gap:4px;margin-top:4px">
      <label class="small"><input type="checkbox" id="an-fatigue-a"> Усталость (2-й/3-й матч за день, −50 Elo)</label>
      <label class="small"><input type="checkbox" id="an-low-faceit-a"> Китай / Корея (5EWin / PW) — снизить вес FACEIT Elo</label>
    </div>
  </div>

  <div class="card">
    <div class="row" style="justify-content:space-between;margin-bottom:6px">
      <h3 style="margin:0">Команда B</h3>
      <div class="ext-links" id="an-links-b"></div>
    </div>
    <div class="field"><label>Название команды</label><input type="text" id="an-name-b" style="width:100%" placeholder="Например: Nemiga" oninput="updateTeamLinks('b')"></div>
    <div class="field"><label>Состав и FACEIT Elo (по строке: Ник: Elo)</label>
      <textarea id="an-players-b" rows="5" placeholder="1eeR: 3480&#10;khaN: 3658&#10;riskyb0b: 3793&#10;Xant3r: 3314&#10;zweih: 4039"></textarea>
    </div>
    <div class="field">
      <div class="row" style="justify-content:space-between"><label style="margin:0">Статистика HLTV (копипаст со страницы или заметка)</label>
        <button type="button" class="ghost btn-sm" onclick="previewHltv('b')">Распарсить HLTV</button>
      </div>
      <textarea id="an-hltv-b" rows="4" placeholder="rank #72, rating 1.01, form LLWLW, mirage 45% (11), ancient 40% (10)"></textarea>
      <div class="small mut" style="margin-top:3px">Если ранга HLTV нет (unranked), модель учтёт это автоматически (~#200) против команды с рангом.</div>
      <div id="an-hltv-preview-b" class="small mut" style="margin-top:4px"></div>
    </div>
    <div class="row">
      <div class="field" style="flex:1;min-width:130px"><label>Стендин</label>
        <select id="an-standin-b" style="width:100%">
          <option value="auto">Авто (из текста HLTV)</option>
          <option value="none">Без замен</option>
          <option value="rifle">Рифлер (−60 Elo)</option>
          <option value="igl_or_awp">IGL / AWP (−120 Elo)</option>
          <option value="unknown">Неизвестный (ПРОПУСК)</option>
        </select>
      </div>
      <div class="field" style="width:110px"><label>Матчей вместе</label><input type="number" id="an-together-b" min="0" placeholder="авто" style="width:100%"></div>
    </div>
    <div class="row">
      <div class="field" style="flex:1"><label>Пинг / регион</label>
        <select id="an-ping-b" style="width:100%">
          <option value="0">Нейтрально (0)</option>
          <option value="1">Преимущество (+1)</option>
          <option value="-1">Хуже соперника (−1)</option>
        </select>
      </div>
      <div class="field" style="flex:1"><label>Мотивация</label>
        <select id="an-mot-b" style="width:100%">
          <option value="normal">Обычная</option>
          <option value="high">Высокая</option>
          <option value="low">Низкая (−60 / стоп)</option>
        </select>
      </div>
    </div>
    <div style="display:flex;flex-direction:column;gap:4px;margin-top:4px">
      <label class="small"><input type="checkbox" id="an-fatigue-b"> Усталость (2-й/3-й матч за день, −50 Elo)</label>
      <label class="small"><input type="checkbox" id="an-low-faceit-b"> Китай / Корея (5EWin / PW) — снизить вес FACEIT Elo</label>
    </div>
  </div>
</div>

<div class="card">
  <h3 style="margin-top:0">Коэффициенты БК (Победа A / Победа B)</h3>
  <div class="table-wrap">
    <table>
      <tr><th>Букмекер</th><th class="n">Победа A</th><th class="n">Победа B</th><th class="small mut">Примечание</th></tr>
      <tr><td><b>Фонбет</b></td><td class="n"><input class="bk-in" type="number" step="0.01" id="bk-fonbet-a" placeholder="1.85"></td><td class="n"><input class="bk-in" type="number" step="0.01" id="bk-fonbet-b" placeholder="1.95"></td><td class="small mut">Основная БК</td></tr>
      <tr><td><b>Винлайн</b></td><td class="n"><input class="bk-in" type="number" step="0.01" id="bk-winline-a" placeholder=""></td><td class="n"><input class="bk-in" type="number" step="0.01" id="bk-winline-b" placeholder=""></td><td class="small mut">Основная БК</td></tr>
      <tr><td><b>Бетбум</b></td><td class="n"><input class="bk-in" type="number" step="0.01" id="bk-betboom-a" placeholder=""></td><td class="n"><input class="bk-in" type="number" step="0.01" id="bk-betboom-b" placeholder=""></td><td class="small mut">Основная БК</td></tr>
      <tr><td><b>Лига Ставок</b></td><td class="n"><input class="bk-in" type="number" step="0.01" id="bk-ligastavok-a" placeholder=""></td><td class="n"><input class="bk-in" type="number" step="0.01" id="bk-ligastavok-b" placeholder=""></td><td class="small mut">Основная БК</td></tr>
      <tr><td>Pinnacle (открытие)</td><td class="n"><input class="bk-in" type="number" step="0.01" id="pin-open-a" placeholder=""></td><td class="n"><input class="bk-in" type="number" step="0.01" id="pin-open-b" placeholder=""></td><td class="small mut">Опц. — контроль прогруза</td></tr>
      <tr><td>Pinnacle (текущий)</td><td class="n"><input class="bk-in" type="number" step="0.01" id="pin-curr-a" placeholder=""></td><td class="n"><input class="bk-in" type="number" step="0.01" id="pin-curr-b" placeholder=""></td><td class="small mut">Падение ≥15% против нас → СТОП</td></tr>
    </table>
  </div>
  <div class="row" style="margin-top:12px">
    <button type="button" onclick="runAnalyze()">Рассчитать рекомендацию</button>
    <span id="an-status" class="small mut"></span>
  </div>
</div>

<div id="an-result" style="display:none"></div>
"""

JOURNAL_TAB_HTML = r"""
<div class="row" style="justify-content:space-between">
  <div>
    <h2 style="margin-bottom:2px">Журнал ставок и пропусков</h2>
    <div id="jr-path" class="small mut"></div>
  </div>
  <button type="button" class="ghost btn-sm" onclick="loadJournal()">↻ Обновить</button>
</div>
<div id="jr-summary" class="kpi-grid"></div>
<div class="card">
  <div class="table-wrap" id="jr-table">Загрузка…</div>
</div>
"""


def tabs_shell(tournament_inner, active_tab="tournament"):
    cache_stats = {}
    c = get_cache()
    if c is not None:
        cache_stats = c.stats()
    cache_info = "%d зап." % cache_stats.get("active", 0)
    return (
        '<div class="tabs">'
        '<button type="button" class="tab-btn%s" data-tab="tournament" onclick="switchTab(\'tournament\')">Турнир (Elo)</button>'
        '<button type="button" class="tab-btn%s" data-tab="analyze" onclick="switchTab(\'analyze\')">Анализ матча (Ставки)</button>'
        '<button type="button" class="tab-btn%s" data-tab="journal" onclick="switchTab(\'journal\')">Журнал ставок</button>'
        '</div>'
        '<section id="tab-tournament" class="tab-pane%s">%s</section>'
        '<section id="tab-analyze" class="tab-pane%s">%s</section>'
        '<section id="tab-journal" class="tab-pane%s">%s</section>'
        '<p style="margin-top:28px;display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
        '<a class="btn ghost btn-sm" href="/results">Открыть папку с таблицами</a>'
        '<button type="button" class="ghost btn-sm" onclick="clearCache()">Сбросить кэш (<span id="cache-count">%s</span>)</button>'
        '<a class="btn ghost btn-sm" href="/quit">Выключить приложение</a>'
        '<span id="footer-msg" class="small mut"></span></p>'
        % (
            " active" if active_tab == "tournament" else "",
            " active" if active_tab == "analyze" else "",
            " active" if active_tab == "journal" else "",
            " active" if active_tab == "tournament" else "",
            tournament_inner,
            " active" if active_tab == "analyze" else "",
            ANALYZE_TAB_HTML,
            " active" if active_tab == "journal" else "",
            JOURNAL_TAB_HTML,
            cache_info,
        )
    )


APP_JS = r"""
let TOURNAMENT_DATA = null;
let LAST_ANALYSIS = null;
const RICH_PLAYERS = {a: [], b: []};

function esc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

function switchTab(name) {
  document.querySelectorAll(".tab-btn").forEach(b => {
    b.classList.toggle("active", b.dataset.tab === name);
  });
  document.querySelectorAll(".tab-pane").forEach(p => {
    p.classList.toggle("active", p.id === "tab-" + name);
  });
  if (location.hash !== "#" + name) {
    history.replaceState(null, "", "#" + name);
  }
  if (name === "journal") loadJournal();
}

function updateTeamLinks(side) {
  const el = document.getElementById("an-name-" + side);
  const box = document.getElementById("an-links-" + side);
  if (!el || !box) return;
  const q = encodeURIComponent(el.value.trim());
  if (!q) { box.innerHTML = ""; return; }
  box.innerHTML =
    '<a href="https://www.hltv.org/search?query=' + q + '" target="_blank">HLTV ↗</a>' +
    '<a href="https://bo3.gg/search?q=' + q + '" target="_blank">Bo3.gg ↗</a>';
}

function toggleMapChip(m) {
  const inp = document.getElementById("an-maps");
  const cur = inp.value.split(/[,;]+/).map(x => x.trim().toLowerCase()).filter(Boolean);
  const idx = cur.indexOf(m);
  if (idx >= 0) cur.splice(idx, 1);
  else cur.push(m);
  inp.value = cur.join(", ");
}

function fillAnalyzeSide(side, teamObj) {
  if (!teamObj) return;
  document.getElementById("an-name-" + side).value = teamObj.name || "";
  updateTeamLinks(side);
  const active = (teamObj.players || []).filter(p => !p.bench);
  RICH_PLAYERS[side] = active;
  const lines = active.map(p => {
    const nick = p.name || p.faceit_nick || "player";
    const elo = typeof p.elo === "number" ? p.elo : "?";
    const stale = typeof p.stale_days === "number" && p.stale_days > 60 ? " [stale=" + Math.round(p.stale_days) + "]" : "";
    return nick + ": " + elo + stale;
  });
  document.getElementById("an-players-" + side).value = lines.join("\n");
}

function populateAnalyzeLoaders(res) {
  if (!res || !res.teams || !res.teams.length) return;
  const bar = document.getElementById("an-tourney-loader");
  const selA = document.getElementById("an-load-a");
  const selB = document.getElementById("an-load-b");
  if (!bar || !selA || !selB) return;
  const opts = res.teams.map((t, i) => '<option value="' + i + '">' + esc(t.name) + '</option>').join("");
  selA.innerHTML = opts;
  selB.innerHTML = opts;
  if (res.teams.length > 1) selB.value = "1";
  bar.style.display = "flex";
}

function loadFromAnalyzeDropdowns() {
  if (!TOURNAMENT_DATA || !TOURNAMENT_DATA.teams) return;
  const ia = parseInt(document.getElementById("an-load-a").value, 10);
  const ib = parseInt(document.getElementById("an-load-b").value, 10);
  document.getElementById("an-tournament").value = TOURNAMENT_DATA.title || "";
  fillAnalyzeSide("a", TOURNAMENT_DATA.teams[ia]);
  fillAnalyzeSide("b", TOURNAMENT_DATA.teams[ib]);
}

function sendPickedTeams() {
  if (!TOURNAMENT_DATA || !TOURNAMENT_DATA.teams) return;
  const ia = parseInt(document.getElementById("pick-team-a").value, 10);
  const ib = parseInt(document.getElementById("pick-team-b").value, 10);
  document.getElementById("an-tournament").value = TOURNAMENT_DATA.title || "";
  fillAnalyzeSide("a", TOURNAMENT_DATA.teams[ia]);
  fillAnalyzeSide("b", TOURNAMENT_DATA.teams[ib]);
  switchTab("analyze");
}

function quickPickTeam(idx, side) {
  if (!TOURNAMENT_DATA || !TOURNAMENT_DATA.teams) return;
  document.getElementById("an-tournament").value = TOURNAMENT_DATA.title || "";
  fillAnalyzeSide(side, TOURNAMENT_DATA.teams[idx]);
  const pickSel = document.getElementById("pick-team-" + side);
  if (pickSel) pickSel.value = String(idx);
  if (side === "b") switchTab("analyze");
}

async function previewHltv(side) {
  const txt = document.getElementById("an-hltv-" + side).value;
  const box = document.getElementById("an-hltv-preview-" + side);
  if (!txt.trim()) { box.textContent = "Поле HLTV пустое."; return; }
  const r = await fetch("/api/hltv-parse", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({text: txt})
  });
  const d = await r.json();
  const parts = [];
  if (d.rank) parts.push("ранг #" + d.rank);
  if (d.avg_rating) parts.push("рейтинг " + d.avg_rating);
  if (d.recent_form && d.recent_form.length) parts.push("форма " + d.recent_form.join(""));
  const mkeys = Object.keys(d.maps || {});
  if (mkeys.length) {
    parts.push("карты: " + mkeys.map(k => k + " " + Math.round(d.maps[k].winrate * 100) + "%(" + d.maps[k].played + ")").join(", "));
  }
  if (d.standin_info && d.standin_info !== "none") parts.push("стендин: " + d.standin_info);
  if (d.matches_together != null) parts.push("вместе: " + d.matches_together);
  box.textContent = parts.length ? "Распознано: " + parts.join(" · ") : "Не удалось распознать метрики HLTV.";
}

function buildPlayersPayload(side) {
  const txt = document.getElementById("an-players-" + side).value.trim();
  const richByNick = {};
  (RICH_PLAYERS[side] || []).forEach(p => {
    const k = String(p.name || p.faceit_nick || "").toLowerCase();
    if (k) richByNick[k] = p;
  });
  if (!txt) return [];
  const lines = txt.split(/\n+/).map(x => x.trim()).filter(Boolean);
  const out = [];
  lines.forEach((line, idx) => {
    const m = line.match(/^(.+?)\s*[:=\-]\s*(\d{3,4})\b/);
    let nick = "player_" + (idx + 1);
    let elo = null;
    if (m) {
      nick = m[1].trim();
      elo = parseInt(m[2], 10);
    } else {
      const nm = line.match(/\b(\d{3,4})\b/);
      if (nm) elo = parseInt(nm[1], 10);
      else nick = line;
    }
    const base = richByNick[nick.toLowerCase()] ? Object.assign({}, richByNick[nick.toLowerCase()]) : {};
    base.name = nick;
    base.nick = nick;
    base.elo = elo;
    if (base.verified === undefined) base.verified = elo !== null;
    const sm = line.match(/stale\s*=\s*(\d+(?:\.\d+)?)/i);
    if (sm) base.stale_days = parseFloat(sm[1]);
    out.push(base);
  });
  return out;
}

function numOrNull(id) {
  const v = parseFloat(document.getElementById(id).value);
  return Number.isFinite(v) ? v : null;
}

function collectTeam(side) {
  const standin = document.getElementById("an-standin-" + side).value;
  const togetherRaw = document.getElementById("an-together-" + side).value.trim();
  const hltv = {};
  if (standin !== "auto") hltv.standin_info = standin;
  if (togetherRaw !== "") hltv.matches_together = parseInt(togetherRaw, 10);
  return {
    name: document.getElementById("an-name-" + side).value.trim() || ("Team " + side.toUpperCase()),
    players: buildPlayersPayload(side),
    hltv_text: document.getElementById("an-hltv-" + side).value,
    hltv: hltv,
    context: {
      ping_advantage: parseInt(document.getElementById("an-ping-" + side).value, 10) || 0,
      motivation: document.getElementById("an-mot-" + side).value,
      fatigue: document.getElementById("an-fatigue-" + side).checked,
      low_faceit_reliability: document.getElementById("an-low-faceit-" + side).checked
    }
  };
}

async function runAnalyze() {
  const st = document.getElementById("an-status");
  st.textContent = "Считаю…";
  const odds = {};
  const bks = [
    ["Фонбет", "bk-fonbet-a", "bk-fonbet-b"],
    ["Винлайн", "bk-winline-a", "bk-winline-b"],
    ["Бетбум", "bk-betboom-a", "bk-betboom-b"],
    ["Лига Ставок", "bk-ligastavok-a", "bk-ligastavok-b"]
  ];
  bks.forEach(([name, idA, idB]) => {
    const a = numOrNull(idA), b = numOrNull(idB);
    if (a || b) odds[name] = [a, b];
  });
  const poA = numOrNull("pin-open-a"), poB = numOrNull("pin-open-b");
  const pcA = numOrNull("pin-curr-a"), pcB = numOrNull("pin-curr-b");

  const payload = {
    tournament: document.getElementById("an-tournament").value.trim(),
    format: document.getElementById("an-format").value,
    bankroll_stage: document.getElementById("an-bankroll").value,
    expected_maps: document.getElementById("an-maps").value,
    lineups_confirmed: document.getElementById("an-lineups").checked,
    suspicious_tournament: document.getElementById("an-suspicious").checked,
    team_a: collectTeam("a"),
    team_b: collectTeam("b"),
    odds: odds,
    pinnacle_open: (poA && poB) ? [poA, poB] : null,
    pinnacle_current: (pcA && pcB) ? [pcA, pcB] : null
  };

  try {
    const r = await fetch("/api/analyze", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload)
    });
    const res = await r.json();
    if (!r.ok) { st.textContent = res.error || "Ошибка расчёта"; return; }
    LAST_ANALYSIS = res;
    st.textContent = "";
    renderAnalysisResult(res);
  } catch (e) {
    st.textContent = "Ошибка сети: " + e;
  }
}

function fmtSigned(v) {
  const n = Number(v || 0);
  if (Math.abs(n) < 0.5) return "+0";
  return (n >= 0 ? "+" : "−") + Math.abs(n).toFixed(0);
}

function renderAnalysisResult(res) {
  const box = document.getElementById("an-result");
  const rec = res.recommendation || {};
  const probs = res.probabilities || {};
  const adj = res.adjustments || {};
  const h = adj.hltv || {};
  const c = adj.context || {};
  const sk = res.skeptic || {};
  const ta = res.team_a || {};
  const tb = res.team_b || {};

  const icon = rec.verdict === "BET" ? "🟢" : (rec.verdict === "HALF_BET" ? "🟠" : (rec.verdict === "WAIT_VETO" ? "🟡" : "🔴"));
  const pickTxt = rec.pick_team ? (" · " + esc(rec.pick_team)) : "";
  const stakeTxt = rec.stake_pct ? (" · Ставка " + rec.stake_pct.toFixed(2) + "% банка") : "";

  let bkRows = "";
  const byBk = (res.market || {}).by_bookmaker || {};
  Object.keys(byBk).forEach(bk => {
    const info = byBk[bk];
    bkRows += "<tr><td><b>" + esc(bk) + "</b></td>" +
      "<td class='n'>" + (info.odds_a != null ? info.odds_a.toFixed(2) : "—") + "</td>" +
      "<td class='n'>" + (info.odds_b != null ? info.odds_b.toFixed(2) : "—") + "</td>" +
      "<td class='n'>" + (info.margin_pct != null ? info.margin_pct.toFixed(1) + "%" : "—") + "</td>" +
      "<td class='n'>" + (info.ev_a_pct != null ? (info.ev_a_pct >= 0 ? "+" : "") + info.ev_a_pct.toFixed(1) + "%" : "—") + "</td>" +
      "<td class='n'>" + (info.ev_b_pct != null ? (info.ev_b_pct >= 0 ? "+" : "") + info.ev_b_pct.toFixed(1) + "%" : "—") + "</td></tr>";
  });

  const redHtml = (sk.red_flags || []).length
    ? sk.red_flags.map(f => "<div><span class='badge err'>RED</span> " + esc(f) + "</div>").join("")
    : "<div class='small mut'>Красных флагов нет</div>";
  const yelHtml = (sk.yellow_flags || []).length
    ? sk.yellow_flags.map(f => "<div><span class='badge warn'>YELLOW</span> " + esc(f) + "</div>").join("")
    : "<div class='small mut'>Жёлтых флагов нет</div>";
  const notesHtml = (sk.notes || []).length
    ? '<div style="margin-top:6px">' + sk.notes.map(n => "<div class='small'><span class='badge'>INFO</span> " + esc(n) + "</div>").join("") + '</div>'
    : "";

  const eloDelta = adj.delta_elo_weighted != null ? adj.delta_elo_weighted : adj.delta_elo_base;
  const eloWeightPct = adj.faceit_elo_weight != null ? Math.round(adj.faceit_elo_weight * 100) : 100;
  const lowRelTag = (adj.low_faceit_reliability_teams || []).length ? " · 5EWin/PW" : "";
  const eloWeightNote = (eloWeightPct < 100 || lowRelTag) ? (' <span class="small mut">(вес ' + eloWeightPct + '%' + lowRelTag + ')</span>') : "";

  box.innerHTML =
    '<div class="card">' +
      '<div class="banner ' + esc(rec.verdict) + '">' + icon + ' ' + esc(rec.verdict_ru || rec.verdict) + pickTxt + stakeTxt + '</div>' +
      '<div class="kpi-grid">' +
        '<div class="kpi"><div class="small mut">Вероятность модели</div><div class="val">' + (probs.prob_a * 100).toFixed(1) + '% / ' + (probs.prob_b * 100).toFixed(1) + '%</div></div>' +
        '<div class="kpi"><div class="small mut">Справедливый кэф</div><div class="val">' + probs.fair_odds_a.toFixed(2) + ' / ' + probs.fair_odds_b.toFixed(2) + '</div></div>' +
        '<div class="kpi"><div class="small mut">Лучшая БК</div><div class="val">' + (rec.bookmaker ? esc(rec.bookmaker) + " " + rec.odds.toFixed(2) : "—") + '</div></div>' +
        '<div class="kpi"><div class="small mut">Перевес (EV)</div><div class="val">' + (rec.ev_pct != null ? (rec.ev_pct >= 0 ? "+" : "") + rec.ev_pct.toFixed(1) + "%" : "—") + '</div></div>' +
        '<div class="kpi"><div class="small mut">Ставка</div><div class="val">' + (rec.stake_pct || 0).toFixed(2) + '%</div></div>' +
      '</div>' +
      '<div class="two-col">' +
        '<div><h3>Математика (Δ Elo в пользу ' + esc(ta.name) + ')</h3><table>' +
          '<tr><td>FACEIT Elo (ср. / эфф.)</td><td class="n">' + (ta.elo_eff != null ? Math.round(ta.elo_eff) : "—") + ' vs ' + (tb.elo_eff != null ? Math.round(tb.elo_eff) : "—") + ' (<b>' + fmtSigned(eloDelta) + '</b>)' + eloWeightNote + '</td></tr>' +
          '<tr><td>HLTV рейтинг / ранг</td><td class="n">' + fmtSigned(h.rating_elo) + ' / ' + fmtSigned(h.rank_elo) + '</td></tr>' +
          '<tr><td>HLTV форма / маппул</td><td class="n">' + fmtSigned(h.form_elo) + ' / ' + fmtSigned(h.mappool_elo) + '</td></tr>' +
          '<tr><td>Контекст (стендин/микс/пинг/мот./уст.)</td><td class="n"><b>' + fmtSigned(c.total) + '</b></td></tr>' +
          '<tr><td><b>Итоговый Δ Elo</b></td><td class="n"><b>' + fmtSigned(adj.delta_total) + '</b></td></tr>' +
        '</table></div>' +
        '<div><h3>Проверка Скептика</h3>' + redHtml + '<div style="margin-top:6px">' + yelHtml + '</div>' + notesHtml + '</div>' +
      '</div>' +
      (bkRows ? '<h3>Сравнение БК</h3><div class="table-wrap"><table><tr><th>БК</th><th class="n">' + esc(ta.name) + '</th><th class="n">' + esc(tb.name) + '</th><th class="n">Маржа</th><th class="n">EV A</th><th class="n">EV B</th></tr>' + bkRows + '</table></div>' : '') +
      '<h3>Карточка рекомендации</h3>' +
      '<pre id="an-card-text">' + esc(res.card || "") + '</pre>' +
      '<div class="row">' +
        '<button type="button" class="ghost" onclick="copyCard()">Скопировать карточку</button>' +
        '<input type="text" id="an-save-note" placeholder="Заметка к журналу (необяз.)" style="flex:1;min-width:180px">' +
        '<button type="button" onclick="saveAnalysisToJournal()">Сохранить в журнал</button>' +
        '<span id="an-save-msg" class="small mut"></span>' +
      '</div>' +
    '</div>';
  box.style.display = "block";
  box.scrollIntoView({behavior: "smooth", block: "nearest"});
}

async function copyCard() {
  const txt = document.getElementById("an-card-text").textContent;
  try {
    await navigator.clipboard.writeText(txt);
    document.getElementById("an-save-msg").textContent = "Скопировано ✓";
  } catch (e) {
    document.getElementById("an-save-msg").textContent = "Не удалось скопировать автоматически.";
  }
}

async function saveAnalysisToJournal() {
  if (!LAST_ANALYSIS) return;
  const note = document.getElementById("an-save-note").value.trim();
  const r = await fetch("/api/journal/add", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({result: LAST_ANALYSIS, note: note})
  });
  const d = await r.json();
  const msg = document.getElementById("an-save-msg");
  if (r.ok) {
    msg.textContent = "Сохранено в журнал ✓ (id: " + d.entry.id + ")";
  } else {
    msg.textContent = d.error || "Ошибка сохранения";
  }
}

async function loadJournal() {
  const r = await fetch("/api/journal");
  const d = await r.json();
  const s = d.summary || {};
  document.getElementById("jr-path").textContent = d.path ? ("Файл: " + d.path) : "";
  const pnlColor = (s.total_pnl_pct || 0) >= 0 ? "color:var(--okfg)" : "color:var(--errfg)";
  document.getElementById("jr-summary").innerHTML =
    '<div class="kpi"><div class="small mut">Записей (ставки / пропуски)</div><div class="val">' + s.total_entries + ' <span class="small mut">(' + s.total_bets + ' / ' + s.total_skips + ')</span></div></div>' +
    '<div class="kpi"><div class="small mut">Винрейт (W/L/V)</div><div class="val">' + (s.winrate_pct != null ? s.winrate_pct.toFixed(1) + "%" : "—") + ' <span class="small mut">(' + s.wins + '/' + s.losses + '/' + s.voids + ')</span></div></div>' +
    '<div class="kpi"><div class="small mut">PnL (% банка)</div><div class="val" style="' + pnlColor + '">' + (s.total_pnl_pct >= 0 ? "+" : "") + (s.total_pnl_pct || 0).toFixed(2) + '%</div></div>' +
    '<div class="kpi"><div class="small mut">ROI</div><div class="val">' + (s.roi_pct != null ? (s.roi_pct >= 0 ? "+" : "") + s.roi_pct.toFixed(2) + "%" : "—") + '</div></div>' +
    '<div class="kpi"><div class="small mut">Средний CLV</div><div class="val">' + (s.avg_clv_pct != null ? (s.avg_clv_pct >= 0 ? "+" : "") + s.avg_clv_pct.toFixed(2) + "%" : "—") + '</div></div>' +
    '<div class="kpi"><div class="small mut">Аудит пропусков (W/L)</div><div class="val">' + s.skip_wins + ' / ' + s.skip_losses + '</div></div>';

  const entries = (d.entries || []).slice().reverse();
  if (!entries.length) {
    document.getElementById("jr-table").innerHTML = '<div class="mut">Журнал пока пуст. Сделайте разбор во вкладке «Анализ матча» и нажмите «Сохранить в журнал».</div>';
    return;
  }
  const rows = entries.map(e => {
    const vCls = e.verdict === "BET" ? "ok" : (e.verdict === "SKIP" ? "err" : "warn");
    const outBadge = e.outcome ? '<span class="badge ' + (e.outcome === "WIN" ? "ok" : (e.outcome === "LOSS" ? "err" : "")) + '">' + esc(e.outcome) + '</span>' : '<span class="small mut">ожидает</span>';
    const pnlTxt = e.pnl_pct != null ? ((e.pnl_pct >= 0 ? "+" : "") + e.pnl_pct.toFixed(2) + "%") : "—";
    const clvTxt = e.clv_pct != null ? ((e.clv_pct >= 0 ? "+" : "") + e.clv_pct.toFixed(2) + "%") : "—";
    return '<tr>' +
      '<td class="small mut">' + esc(e.timestamp) + '</td>' +
      '<td><b>' + esc(e.match) + '</b><div class="small mut">' + esc(e.tournament) + ' · ' + esc(e.format) + '</div>' + (e.note ? '<div class="small">' + esc(e.note) + '</div>' : '') + '</td>' +
      '<td><span class="badge ' + vCls + '">' + esc(e.verdict) + '</span><div class="small">' + esc(e.pick_team || "—") + '</div></td>' +
      '<td class="n">' + esc(e.bookmaker || "—") + ' ' + (e.taken_odds != null ? e.taken_odds.toFixed(2) : "") + '<div class="small mut">EV ' + (e.ev_pct != null ? (e.ev_pct >= 0 ? "+" : "") + e.ev_pct.toFixed(1) + "%" : "—") + '</div></td>' +
      '<td class="n">' + (e.stake_pct != null ? e.stake_pct.toFixed(2) + "%" : "0%") + '</td>' +
      '<td class="n">' + outBadge + '<div class="small">PnL: ' + pnlTxt + ' · CLV: ' + clvTxt + '</div></td>' +
      '<td><div class="row" style="gap:4px">' +
        '<input type="number" step="0.01" id="cl-' + esc(e.id) + '" value="' + (e.closing_odds != null ? e.closing_odds : "") + '" placeholder="Кэф закр." style="width:76px;padding:4px 6px;font-size:12px">' +
        '<button type="button" class="btn-sm btn-ok" onclick="settleEntry(\'' + esc(e.id) + '\',\'WIN\')">WIN</button>' +
        '<button type="button" class="btn-sm btn-loss" onclick="settleEntry(\'' + esc(e.id) + '\',\'LOSS\')">LOSS</button>' +
        '<button type="button" class="btn-sm btn-void" onclick="settleEntry(\'' + esc(e.id) + '\',\'VOID\')">VOID</button>' +
      '</div></td></tr>';
  }).join("");
  document.getElementById("jr-table").innerHTML =
    '<table><tr><th>Дата</th><th>Матч</th><th>Вердикт</th><th class="n">БК / EV</th><th class="n">Ставка</th><th class="n">Исход / PnL</th><th>Отметить исход</th></tr>' + rows + '</table>';
}

async function settleEntry(id, outcome) {
  const inp = document.getElementById("cl-" + id);
  const val = inp && inp.value.trim() ? parseFloat(inp.value) : null;
  const r = await fetch("/api/journal/settle", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({id: id, outcome: outcome, closing_odds: Number.isFinite(val) ? val : null})
  });
  if (r.ok) loadJournal();
}

const FACEIT_TEAM_ROSTERS = {};

function renderPlayerTeamsBox(data) {
  const pl = data.player || {};
  const teams = data.teams || [];
  const pNick = pl.nickname || "";
  const teamsLink = pl.teams_url
    ? ' · <a href="' + esc(pl.teams_url) + '" target="_blank" style="color:var(--acc)">Вкладка Teams на FACEIT ↗</a>'
    : "";
  let head = '<div class="row" style="justify-content:space-between;margin-bottom:4px">' +
    '<span><b>Команды ' + esc(pNick || "игрока") + '</b>' + (pl.elo ? ' <span class="mut">(' + pl.elo + ' Elo)</span>' : '') + teamsLink + '</span>' +
    '</div>';
  if (!teams.length) {
    return '<div class="pt-box">' + head + '<div class="mut">На FACEIT нет CS2-команд у этого игрока.</div></div>';
  }
  const items = teams.map(t => {
    const dt = t.updated_at ? String(t.updated_at).slice(0, 10) : "";
    const tag = t.nickname && t.nickname.toLowerCase() !== (t.name || "").toLowerCase()
      ? ' <span class="mut">[' + esc(t.nickname) + ']</span>' : '';
    return '<div class="pt-item">' +
      '<div class="row" style="justify-content:space-between;gap:6px">' +
        '<div><a href="' + esc(t.url) + '" target="_blank" style="color:var(--fg);font-weight:600">' + esc(t.name) + ' ↗</a>' + tag +
        ' <span class="mut">· ' + (t.members_count || 0) + ' игр.' + (dt ? ' · обн. ' + esc(dt) : '') + '</span></div>' +
        '<button type="button" class="ghost btn-xs" data-tid="' + esc(t.id) + '" onclick="loadTeamRoster(this)">Состав и Elo</button>' +
      '</div>' +
      '<div class="pt-roster-slot"></div>' +
    '</div>';
  }).join("");
  return '<div class="pt-box">' + head + items + '</div>';
}

async function fetchAndRenderPlayerTeams(container, pid, nick) {
  container.innerHTML = '<div class="pt-box mut">Загружаю вкладку команд с FACEIT…</div>';
  const params = new URLSearchParams();
  if (pid) params.set("id", pid);
  if (nick) params.set("nick", nick);
  try {
    const r = await fetch("/api/player/teams?" + params.toString());
    const d = await r.json();
    if (!r.ok) {
      container.innerHTML = '<div class="pt-box" style="color:var(--errfg)">' + esc(d.error || "Не удалось загрузить команды") + '</div>';
      return;
    }
    container.innerHTML = renderPlayerTeamsBox(d);
  } catch (e) {
    container.innerHTML = '<div class="pt-box" style="color:var(--errfg)">Ошибка сети: ' + esc(e) + '</div>';
  }
}

async function togglePlayerTeams(btn) {
  const tr = btn.closest("tr");
  const ptRow = tr ? tr.nextElementSibling : null;
  if (!ptRow || !ptRow.classList.contains("pt-row")) return;
  if (ptRow.style.display !== "none") {
    ptRow.style.display = "none";
    return;
  }
  ptRow.style.display = "";
  const cell = ptRow.querySelector("td");
  if (ptRow.dataset.loaded === "1") return;
  ptRow.dataset.loaded = "1";
  await fetchAndRenderPlayerTeams(cell, btn.dataset.pid || "", btn.dataset.nick || "");
}

async function lookupManualPlayerTeams() {
  const inp = document.getElementById("pt-manual-nick");
  const out = document.getElementById("pt-manual-out");
  if (!inp || !out) return;
  const nick = inp.value.trim();
  if (!nick) { out.innerHTML = '<div class="small mut">Введите ник игрока на FACEIT.</div>'; return; }
  await fetchAndRenderPlayerTeams(out, "", nick);
}

async function loadTeamRoster(btn) {
  const tid = btn.dataset.tid || "";
  const item = btn.closest(".pt-item");
  const slot = item ? item.querySelector(".pt-roster-slot") : null;
  if (!tid || !slot) return;
  if (slot.dataset.open === "1") {
    slot.innerHTML = "";
    slot.dataset.open = "0";
    return;
  }
  slot.dataset.open = "1";
  slot.innerHTML = '<div class="pt-roster mut">Загружаю состав и Elo…</div>';
  try {
    let d = FACEIT_TEAM_ROSTERS[tid];
    if (!d) {
      const r = await fetch("/api/team/roster?id=" + encodeURIComponent(tid));
      d = await r.json();
      if (!r.ok) {
        slot.innerHTML = '<div class="pt-roster" style="color:var(--errfg)">' + esc(d.error || "Не удалось загрузить состав") + '</div>';
        return;
      }
      FACEIT_TEAM_ROSTERS[tid] = d;
    }
    const avgTxt = d.avg ? ("сред. " + d.avg + (d.elo_eff ? " · эфф. " + d.elo_eff : "")) : "Elo н/д";
    const rows = (d.players || []).map(p => {
      const pUrl = "https://www.faceit.com/ru/players/" + encodeURIComponent(p.faceit_nick || p.name || "");
      const eloStr = typeof p.elo === "number" ? String(p.elo) : "?";
      const lvlStr = p.level ? '<span class="lvl">' + p.level + '</span>' : '';
      return '<div class="row" style="justify-content:space-between;padding:2px 0">' +
        '<a href="' + esc(pUrl) + '" target="_blank">' + esc(p.name) + '</a>' +
        '<span class="n">' + eloStr + lvlStr + '</span></div>';
    }).join("");
    const trunc = d.truncated ? '<div class="mut" style="margin-top:4px">Показаны первые ' + d.players.length + ' из ' + d.total_members + ' участников.</div>' : '';
    slot.innerHTML = '<div class="pt-roster">' +
      '<div class="row" style="justify-content:space-between;margin-bottom:4px">' +
        '<b>' + esc(avgTxt) + '</b>' +
        '<span class="row" style="gap:4px">' +
          '<button type="button" class="ghost btn-xs" data-tid="' + esc(tid) + '" onclick="pickFaceitTeamToAnalyze(this,\'a\')">→ A</button>' +
          '<button type="button" class="ghost btn-xs" data-tid="' + esc(tid) + '" onclick="pickFaceitTeamToAnalyze(this,\'b\')">→ B</button>' +
        '</span>' +
      '</div>' +
      (rows || '<div class="mut">Игроки не найдены.</div>') + trunc +
    '</div>';
  } catch (e) {
    slot.innerHTML = '<div class="pt-roster" style="color:var(--errfg)">Ошибка сети: ' + esc(e) + '</div>';
  }
}

function pickFaceitTeamToAnalyze(btn, side) {
  const tid = btn.dataset.tid || "";
  const teamObj = FACEIT_TEAM_ROSTERS[tid];
  if (!teamObj) return;
  fillAnalyzeSide(side, teamObj);
  switchTab("analyze");
}

async function clearCache() {
  const r = await fetch("/api/cache/clear", {method: "POST"});
  const d = await r.json();
  const cnt = document.getElementById("cache-count");
  if (cnt) cnt.textContent = "0 зап.";
  const msg = document.getElementById("footer-msg");
  if (msg) msg.textContent = "Кэш очищен (удалено " + (d.cleared || 0) + " зап.)";
}

async function initApp() {
  const h = (location.hash || "").replace("#", "");
  if (["tournament", "analyze", "journal"].includes(h)) switchTab(h);
  try {
    const r = await fetch("/api/state");
    if (r.ok) {
      const st = await r.json();
      if (st.result) {
        TOURNAMENT_DATA = st.result;
        populateAnalyzeLoaders(st.result);
      }
    }
  } catch (e) {}
}
document.addEventListener("DOMContentLoaded", initApp);
"""


def start_job(url, enrich=True, use_cache=True):
    with JOB_LOCK:
        if JOB["state"] == "running":
            return
        JOB.update(state="running", log=[], result=None, error=None, url=url)

    def log(msg):
        JOB["log"].append(msg)

    def work():
        try:
            JOB["result"] = run_tournament(url, log, enrich=enrich, use_cache=use_cache)
            JOB["state"] = "done"
        except FetchError as ex:
            JOB["error"], JOB["state"] = str(ex), "error"
        except Exception as ex:  # noqa
            JOB["error"], JOB["state"] = "Непредвиденная ошибка: %r" % ex, "error"
    threading.Thread(target=work, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, data, code=200):
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, obj, code=200, filename=None):
        raw = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if filename:
            ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_", filename).strip("_") or "tournament.json"
            if not ascii_name.endswith(".json"):
                ascii_name += ".json"
            utf8_name = urllib.parse.quote(filename, safe=".-_")
            self.send_header(
                "Content-Disposition",
                'attachment; filename="%s"; filename*=UTF-8\'\'%s' % (ascii_name, utf8_name),
            )
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def read_json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8") if n > 0 else "{}"
        return json.loads(raw or "{}")

    def redirect(self, to):
        self.send_response(303)
        self.send_header("Location", to)
        self.end_headers()

    def do_GET(self):
        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path
        qs = urllib.parse.parse_qs(parsed_url.query)

        if path == "/quit":
            self.send(page("<h1>Приложение выключено</h1><p class=mut>Вкладку можно закрыть.</p>"))
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if path == "/results":
            rdir = _results_dir()
            os.makedirs(rdir, exist_ok=True)
            opener = "open" if sys.platform == "darwin" else ("explorer" if os.name == "nt" else "xdg-open")
            subprocess.Popen([opener, rdir])
            return self.redirect("/job" if JOB["state"] != "idle" else "/")

        # JSON API (GET)
        if path == "/api/state":
            c = get_cache()
            return self.send_json({
                "state": JOB["state"],
                "result": JOB["result"],
                "error": JOB["error"],
                "has_key": bool(faceit_key()),
                "cache": c.stats() if c is not None else {},
            })
        if path == "/api/tournament/json":
            if not JOB["result"]:
                return self.send_json({"error": "Турнир ещё не загружен"}, code=404)
            dl = qs.get("download", ["0"])[0] in ("1", "true", "yes")
            fname = None
            if dl:
                slug = re.sub(r"[^\w.-]+", "_", JOB["result"]["title"]).strip("_")[:50] or "tournament"
                fname = "%s_%s.json" % (datetime.date.today().isoformat(), slug)
            return self.send_json(JOB["result"], filename=fname)
        if path == "/api/journal":
            jpath = default_journal_path()
            return self.send_json({
                "path": jpath,
                "summary": compute_summary(jpath),
                "entries": load_entries(jpath),
            })
        if path == "/api/cache/stats":
            c = get_cache()
            return self.send_json(c.stats() if c is not None else {"backend": "disabled"})
        if path == "/api/player/teams":
            pid = (qs.get("id") or [""])[0].strip()
            nick = (qs.get("nick") or [""])[0].strip()
            if not pid and not nick:
                return self.send_json({"error": "Укажите id или nick игрока"}, code=400)
            data = get_player_teams_payload(pid=pid or None, nick=nick or None)
            if not data:
                return self.send_json({"error": "Игрок на FACEIT не найден"}, code=404)
            return self.send_json(data)
        if path == "/api/team/roster":
            tid = (qs.get("id") or [""])[0].strip()
            if not tid:
                return self.send_json({"error": "Укажите id команды"}, code=400)
            data = get_faceit_team_roster_payload(tid)
            if not data:
                return self.send_json({"error": "Команда на FACEIT не найдена"}, code=404)
            return self.send_json(data)

        # HTML-страницы
        if path == "/job":
            st = JOB["state"]
            if st == "running":
                inner = (form_html(JOB["url"]) + '<div class="card"><b>Идёт проверка…</b> '
                         '<span class="mut">обычно 1–3 минуты, страница обновляется сама</span>'
                         '<pre>%s</pre></div>' % html.escape("\n".join(JOB["log"][-12:])))
                return self.send(page(tabs_shell(inner), refresh=True))
            if st == "error":
                inner = form_html(JOB["url"]) + '<div class="card err">%s</div>' % html.escape(JOB["error"])
                return self.send(page(tabs_shell(inner)))
            if st == "done":
                inner = form_html(JOB["url"]) + result_html(JOB["result"])
                return self.send(page(tabs_shell(inner)))

        # Главная: если уже есть готовый результат, показываем его сразу
        if JOB["state"] == "done" and JOB["result"]:
            inner = form_html(JOB["url"]) + result_html(JOB["result"])
        else:
            inner = form_html()
        self.send(page(tabs_shell(inner)))

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path

        # JSON API (POST)
        if path == "/api/hltv-parse":
            try:
                body = self.read_json_body()
            except ValueError:
                return self.send_json({"error": "Некорректный JSON"}, code=400)
            text = body.get("text", "") if isinstance(body, dict) else ""
            return self.send_json(parse_hltv_text(str(text)))

        if path == "/api/analyze":
            try:
                body = self.read_json_body()
                if not isinstance(body, dict):
                    return self.send_json({"error": "Ожидался JSON-объект матча"}, code=400)
                res = run_match_analysis(body)
                return self.send_json(res)
            except ValueError as ex:
                return self.send_json({"error": "Некорректный JSON: %s" % ex}, code=400)
            except Exception as ex:  # noqa
                return self.send_json({"error": "Ошибка анализа: %s" % ex}, code=500)

        if path == "/api/journal/add":
            try:
                body = self.read_json_body()
                if not isinstance(body, dict):
                    return self.send_json({"error": "Ожидался JSON-объект"}, code=400)
                result_obj = body.get("result") if isinstance(body.get("result"), dict) else body
                note = str(body.get("note") or "")
                jpath = default_journal_path()
                entry = append_entry(result_obj, path=jpath, note=note)
                return self.send_json({"entry": entry, "summary": compute_summary(jpath)})
            except ValueError as ex:
                return self.send_json({"error": "Некорректный JSON: %s" % ex}, code=400)
            except Exception as ex:  # noqa
                return self.send_json({"error": "Ошибка записи в журнал: %s" % ex}, code=500)

        if path == "/api/journal/settle":
            try:
                body = self.read_json_body()
                if not isinstance(body, dict):
                    return self.send_json({"error": "Ожидался JSON-объект"}, code=400)
                entry_id = str(body.get("id") or "").strip()
                outcome = str(body.get("outcome") or "").strip()
                closing_odds = body.get("closing_odds")
                note = body.get("note")
                jpath = default_journal_path()
                updated = settle_entry(entry_id, outcome, closing_odds=closing_odds, path=jpath, note=note)
                return self.send_json({"entry": updated, "summary": compute_summary(jpath)})
            except KeyError as ex:
                return self.send_json({"error": str(ex)}, code=404)
            except ValueError as ex:
                return self.send_json({"error": str(ex)}, code=400)

        if path == "/api/cache/clear":
            cleared = clear_all_caches()
            c = get_cache()
            return self.send_json({"cleared": cleared, "stats": c.stats() if c is not None else {}})

        # HTML-формы (/key, /run)
        n = int(self.headers.get("Content-Length") or 0)
        data = urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8"))
        if path == "/key":
            err = save_faceit_key((data.get("key") or [""])[0])
            if err:
                return self.send(page(tabs_shell(form_html(key_msg=err))))
            return self.redirect("/")
        url = (data.get("url") or [""])[0].strip()
        enrich = "enrich" in data or not faceit_key()
        use_cache = "nocache" not in data
        if url:
            start_job(url, enrich=enrich, use_cache=use_cache)
        self.redirect("/job")


class Server(ThreadingHTTPServer):
    # На Windows SO_REUSEADDR позволяет второму экземпляру занять тот же порт — запрещаем
    allow_reuse_address = os.name != "nt"
    daemon_threads = True


def serve(open_browser=True, port=PORT):
    url = "http://localhost:%d" % port
    try:
        srv = Server(("127.0.0.1", port), Handler)
    except OSError:
        # Уже запущено (второй двойной щелчок) — просто открываем страницу
        print("CS Elo уже работает: " + url)
        if open_browser:
            webbrowser.open(url)
        return
    print("CS Elo работает: %s" % url)
    print("Страница откроется в браузере. Чтобы выключить приложение — закройте это окно")
    print("или нажмите «Выключить приложение» на странице.")
    print("Таблицы сохраняются в: %s" % _results_dir())
    if open_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


def _utf8_console():
    """Консоль Windows по умолчанию не в UTF-8 — без этого русский текст может уронить программу."""
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def _build_arg_parser():
    p = argparse.ArgumentParser(
        prog="elo_app.py",
        description="CS2 FACEIT Elo checker, анализатор матчей тир-2/3 и журнал ставок.",
    )
    p.add_argument("target", nargs="?", help="Ссылка на турнир Liquipedia/HLTV, список команд текстом или demo")
    p.add_argument("--json", action="store_true", dest="as_json", help="Вывести чистый JSON в stdout")
    p.add_argument("--analyze", metavar="MATCH_JSON", help="Проанализировать матч из JSON-файла (или '-' для stdin)")
    p.add_argument("--journal-summary", action="store_true", help="Показать сводку журнала ставок")
    p.add_argument("--save-journal", action="store_true", help="Сохранить результат --analyze в журнал ставок")
    p.add_argument("--note", default="", help="Заметка при --save-journal")
    p.add_argument("--no-cache", action="store_true", help="Игнорировать дисковый кэш на этом запуске")
    p.add_argument("--clear-cache", action="store_true", help="Очистить кэш Liquipedia/FACEIT")
    p.add_argument("--no-enrich", action="store_true", help="Не загружать карты и свежесть FACEIT (быстрее)")
    p.add_argument("--no-browser", action="store_true", help="Не открывать браузер при запуске веб-сервера")
    p.add_argument("--port", type=int, default=PORT, help="Порт веб-сервера (по умолчанию 8765)")
    return p


def main(argv=None):
    _utf8_console()
    args = _build_arg_parser().parse_args(argv)

    if args.clear_cache:
        cleared = clear_all_caches()
        if not (args.target or args.analyze or args.journal_summary):
            if args.as_json:
                print(json.dumps({"cleared": cleared}, ensure_ascii=False))
            else:
                print("Кэш очищен (удалено записей: %d)." % cleared)
            return 0

    if args.journal_summary:
        jpath = default_journal_path()
        summary = compute_summary(jpath)
        if args.as_json:
            print(json.dumps({"path": jpath, "summary": summary}, ensure_ascii=False, indent=2))
        else:
            print(format_journal_summary_text(summary, path=jpath))
        return 0

    if args.analyze:
        try:
            if args.analyze == "-":
                payload = json.load(sys.stdin)
            else:
                with open(args.analyze, encoding="utf-8") as fh:
                    payload = json.load(fh)
        except (OSError, ValueError) as ex:
            print("Ошибка чтения JSON: %s" % ex, file=sys.stderr)
            return 1
        res = run_match_analysis(payload)
        if args.save_journal:
            entry = append_entry(res, note=args.note)
            res["journal_entry_id"] = entry["id"]
        if args.as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(res["card"])
        return 0

    if args.target:
        log_fn = lambda m: print("  " + m, file=sys.stderr)
        try:
            res = run_tournament(
                args.target,
                log=log_fn,
                enrich=not args.no_enrich,
                use_cache=not args.no_cache,
            )
        except FetchError as ex:
            if args.as_json:
                print(json.dumps({"error": str(ex)}, ensure_ascii=False))
            else:
                print("Ошибка: " + str(ex))
            return 1
        if args.as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print("\n" + res["title"])
            print(text_table(res))
            print("\nНайдено: %d из %d, ещё %d только по нику (~). CSV: %s"
                  % (res["found"], res["total"], res["unsure"], res["csv"]))
        return 0

    serve(open_browser=not args.no_browser, port=args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
