#!/usr/bin/env python3
# 競馬ペーパー版（仮想資金のみ・実馬券購入なし）
# ルールベース戦略を複数台並列で回し、実レース結果で照合して回収率を記録する。
# Python標準ライブラリのみ、単一ファイル。
#
# 使い方:
#   python3 server.py                  # Web画面+自動運転（既定ポート8807）
#   python3 server.py backtest 20261220      # 中央の照合テスト（最終オッズ使用）
#   python3 server.py backtest 20261225 nar  # 地方の照合テスト
#   python3 server.py once             # 1回だけ判定・精算を実行
#
# 環境変数: KEIBA_HOST（既定127.0.0.1）, KEIBA_PORT（既定8807）
# データ: netkeiba公開ページ（中央=race.netkeiba.com / 地方=nar.netkeiba.com）。
#         9〜21時台に5分間隔で確認し、レース一覧は1日数回まで、
#         各レースのオッズ取得は発走前1回、結果取得は確定まで最大6回。
# 注意: 馬券の購入・投票機能はない。20歳未満は馬券を購入できない。

import html
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE, "keiba.db")
HOST = os.environ.get("KEIBA_HOST", "127.0.0.1")
PORT = int(os.environ.get("KEIBA_PORT", "8807"))
JST = timezone(timedelta(hours=9))
UA = "Mozilla/5.0 (compatible; keiba-paper/1.0; personal use)"
INITIAL = 10000
STAKE = 100

STRATEGIES = [
    {"id": "fav1_win", "name": "1番人気・単勝", "desc": "単勝1番人気を100円"},
    {"id": "fav2_win", "name": "2番人気・単勝", "desc": "単勝2番人気を100円"},
    {"id": "fav1_place", "name": "1番人気・複勝", "desc": "複勝1番人気を100円"},
    {"id": "mid_odds", "name": "中穴帯・単勝", "desc": "単勝5〜10倍で一番人気の馬を100円"},
    {"id": "long_odds", "name": "穴帯・単勝", "desc": "単勝15〜30倍で一番人気の馬を100円"},
]
PLACES = {"01": "札幌", "02": "函館", "03": "福島", "04": "新潟", "05": "東京",
          "06": "中山", "07": "中京", "08": "京都", "09": "阪神", "10": "小倉",
          # 地方競馬（NAR）
          "30": "門別", "35": "盛岡", "36": "水沢", "42": "浦和", "43": "船橋",
          "44": "大井", "45": "川崎", "46": "金沢", "47": "笠松", "48": "名古屋",
          "50": "園田", "51": "姫路", "54": "高知", "55": "佐賀", "65": "帯広"}
ORGS = {"jra": {"label": "中央", "host": "race.netkeiba.com"},
        "nar": {"label": "地方", "host": "nar.netkeiba.com"}}
# 戦略ごとの色（ダークテーマ用）
COLORS = {"fav1_win": "#4da3ff", "fav2_win": "#ffb74d", "fav1_place": "#4caf7d",
          "mid_odds": "#ba68c8", "long_odds": "#e57373"}

_lock = threading.Lock()
_last_fetch = [0.0]


def now_jst():
    return datetime.now(JST)


def fetch(url):
    """相手に負荷をかけないよう最低2秒あけて取得する。"""
    with _lock:
        wait = 2.0 - (time.time() - _last_fetch[0])
        if wait > 0:
            time.sleep(wait)
        _last_fetch[0] = time.time()
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ja"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8", errors="ignore")


# ---------- netkeiba パーサ ----------

def parse_race_list(page, org="jra"):
    """race_list_sub.html からレース一覧を取り出す。"""
    races = []
    # 開催場ブロックごとに分割
    for block in re.split(r'RaceList_DataTitle', page)[1:]:
        # 中央: 「中山 <small>」/ 地方: 「<small>10回</small> 水沢 <small>」
        m = (re.search(r'</small>\s*([一-龥]{2,3})\s*<small>', block)
             or re.search(r'([一-龥]{2})\s*<small>', block))
        place = m.group(1) if m else ""
        for item in re.findall(r'RaceList_DataItem.*?</li>', block, re.S):
            rid = re.search(r'race_id=(\d{12})', item)
            if not rid:
                continue
            title = re.search(r'class="ItemTitle">([^<]+)<', item)
            tm = (re.search(r'RaceList_Itemtime">\s*(\d{1,2}:\d{2})', item)
                  or re.search(r'RaceData">\s*<span>(\d{1,2}:\d{2})</span>', item))
            num = re.search(r'>\s*(\d{1,2})R\s*<', item)
            races.append({
                "race_id": rid.group(1),
                "place": place or PLACES.get(rid.group(1)[4:6], ""),
                "race_no": int(num.group(1)) if num else int(rid.group(1)[-2:]),
                "title": html.unescape(title.group(1).strip()) if title else "",
                "time": tm.group(1) if tm else "",
                "org": org,
            })
    # 重複除去（順序維持）
    seen, out = set(), []
    for r in races:
        if r["race_id"] not in seen:
            seen.add(r["race_id"])
            out.append(r)
    return out


def parse_odds(page):
    """オッズAPI(JSON) -> {馬番: {win, win_ninki, place_min, place_max}}"""
    data = json.loads(page)
    odds = (data.get("data") or {}).get("odds") or {}
    horses = {}
    for umaban, v in (odds.get("1") or {}).items():
        try:
            horses[int(umaban)] = {"win": float(v[0]), "ninki": int(v[2])}
        except (ValueError, IndexError):
            continue
    for umaban, v in (odds.get("2") or {}).items():
        u = int(umaban)
        if u in horses:
            try:
                horses[u]["place_min"] = float(v[0])
                horses[u]["place_max"] = float(v[1])
            except (ValueError, IndexError):
                pass
    return horses


def parse_odds_nar(page):
    """地方オッズAPI(JSON) -> {馬番: {win, ninki}}（単勝のみ取得できる）"""
    data = json.loads(page)
    horses = {}
    for umaban, v in (data.get("ary_odds") or {}).items():
        try:
            horses[int(umaban)] = {"win": float(v["Odds"]), "ninki": int(v["Ninki"])}
        except (ValueError, KeyError, TypeError):
            continue
    return horses


def parse_horse_names(page):
    """出馬表から {馬番: 馬名}"""
    names = {}
    for row in re.findall(r'<tr class="HorseList".*?</tr>', page, re.S):
        u = re.search(r'Umaban\d+(?: Txt_C)?">(\d+)<', row)
        n = re.search(r'HorseName"><a[^>]*title="([^"]+)"', row)
        if u and n:
            names[int(u.group(1))] = html.unescape(n.group(1))
    return names


def parse_payout(page):
    """結果ページの払戻 -> {'win': {馬番: 払戻円}, 'place': {馬番: 払戻円}}（100円あたり）"""
    out = {"win": {}, "place": {}}
    for cls, key in (("Tansho", "win"), ("Fukusho", "place")):
        m = re.search(r'<tr class="%s">(.*?)</tr>' % cls, page, re.S)
        if not m:
            continue
        row = m.group(1)
        res = re.search(r'<td\s+class="Result">(.*?)</td>', row, re.S)
        pay = re.search(r'<td\s+class="Payout">(.*?)</td>', row, re.S)
        if not res or not pay:
            continue
        umabans = [int(x) for x in re.findall(r'<span>(\d+)</span>', res.group(1))]
        amounts = [int(x.replace(",", "")) for x in re.findall(r'([\d,]+)円', pay.group(1))]
        for u, a in zip(umabans, amounts):
            out[key][u] = a
    return out if (out["win"] or out["place"]) else None


# ---------- 戦略 ----------

def pick(strategy_id, horses):
    """horses: {馬番: {win, ninki, ...}} -> (券種, 馬番) or None"""
    if not horses:
        return None
    by_ninki = sorted(horses.items(), key=lambda kv: kv[1]["ninki"])
    if strategy_id == "fav1_win":
        return ("win", by_ninki[0][0])
    if strategy_id == "fav2_win":
        return ("win", by_ninki[1][0]) if len(by_ninki) > 1 else None
    if strategy_id == "fav1_place":
        return ("place", by_ninki[0][0])
    if strategy_id == "mid_odds":
        cands = [(u, h) for u, h in by_ninki if 5.0 <= h["win"] <= 10.0]
        return ("win", cands[0][0]) if cands else None
    if strategy_id == "long_odds":
        cands = [(u, h) for u, h in by_ninki if 15.0 <= h["win"] <= 30.0]
        return ("win", cands[0][0]) if cands else None
    return None


# ---------- DB ----------

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS bets(
        id INTEGER PRIMARY KEY, strategy TEXT, race_id TEXT, race_date TEXT,
        place TEXT, race_no INTEGER, title TEXT, bet_type TEXT, umaban INTEGER,
        horse TEXT, odds REAL, ninki INTEGER, stake INTEGER,
        status TEXT DEFAULT 'pending', payout INTEGER, created_at TEXT,
        UNIQUE(strategy, race_id))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS races_seen(
        race_id TEXT PRIMARY KEY, race_date TEXT, decided INTEGER DEFAULT 0,
        settled INTEGER DEFAULT 0, result_tries INTEGER DEFAULT 0)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS backtests(
        id INTEGER PRIMARY KEY, race_date TEXT, strategy TEXT, races INTEGER,
        hits INTEGER, staked INTEGER, returned INTEGER, created_at TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)""")
    for table in ("bets", "races_seen", "backtests"):
        cols = [r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)]
        if "org" not in cols:
            conn.execute("ALTER TABLE %s ADD COLUMN org TEXT DEFAULT 'jra'" % table)
    return conn


def get_meta(conn, k, default=""):
    row = conn.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return row["v"] if row else default


def set_meta(conn, k, v):
    conn.execute("INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)", (k, v))


# ---------- 取得 ----------

def fetch_races(date_str, org="jra"):
    page = fetch("https://%s/top/race_list_sub.html?kaisai_date=%s"
                 % (ORGS[org]["host"], date_str))
    return parse_race_list(page, org)


def fetch_odds(race_id, org="jra"):
    if org == "nar":
        page = fetch("https://nar.netkeiba.com/api/api_get_nar_odds.html"
                     "?race_id=%s&type=1&action=init" % race_id)
        return parse_odds_nar(page)
    page = fetch("https://race.netkeiba.com/api/api_get_jra_odds.html"
                 "?race_id=%s&type=1&action=init" % race_id)
    return parse_odds(page)


def fetch_names(race_id, org="jra"):
    try:
        page = fetch("https://%s/race/shutuba.html?race_id=%s" % (ORGS[org]["host"], race_id))
        return parse_horse_names(page)
    except Exception:
        return {}


def fetch_payout(race_id, org="jra"):
    page = fetch("https://%s/race/result.html?race_id=%s" % (ORGS[org]["host"], race_id))
    return parse_payout(page)


# ---------- 運転 ----------

def decide_race(conn, race, date_str):
    """発走前に全戦略の買い目を記録する。"""
    horses = fetch_odds(race["race_id"], race.get("org", "jra"))
    if not horses:
        return False
    names = fetch_names(race["race_id"], race.get("org", "jra"))
    for s in STRATEGIES:
        p = pick(s["id"], horses)
        if not p:
            continue
        bet_type, umaban = p
        h = horses[umaban]
        odds = h["win"] if bet_type == "win" else h.get("place_min")
        conn.execute(
            "INSERT OR IGNORE INTO bets(strategy,race_id,race_date,place,race_no,title,"
            "bet_type,umaban,horse,odds,ninki,stake,created_at,org)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (s["id"], race["race_id"], date_str, race["place"], race["race_no"],
             race["title"], bet_type, umaban, names.get(umaban, ""), odds,
             h["ninki"], STAKE, now_jst().isoformat(timespec="seconds"),
             race.get("org", "jra")))
    conn.execute("INSERT OR IGNORE INTO races_seen(race_id,race_date,org) VALUES(?,?,?)",
                 (race["race_id"], date_str, race.get("org", "jra")))
    conn.execute("UPDATE races_seen SET decided=1 WHERE race_id=?", (race["race_id"],))
    conn.commit()
    return True


def settle_race(conn, race_id, org="jra"):
    payout = fetch_payout(race_id, org)
    conn.execute("INSERT OR IGNORE INTO races_seen(race_id,race_date,org) VALUES(?,'',?)",
                 (race_id, org))
    conn.execute("UPDATE races_seen SET result_tries=result_tries+1 WHERE race_id=?", (race_id,))
    if not payout:
        conn.commit()
        return False
    for bet in conn.execute("SELECT * FROM bets WHERE race_id=? AND status='pending'",
                            (race_id,)).fetchall():
        amount = payout[bet["bet_type"]].get(bet["umaban"], 0)
        # 払戻は100円あたり。stakeは100円固定だが一般化しておく
        ret = amount * bet["stake"] // 100
        conn.execute("UPDATE bets SET status='settled', payout=? WHERE id=?", (ret, bet["id"]))
    conn.execute("UPDATE races_seen SET settled=1 WHERE race_id=?", (race_id,))
    conn.commit()
    return True


def tick():
    """5分ごとに呼ばれる。中央・地方とも9〜21時台に動く（地方ナイター対応）。"""
    now = now_jst()
    if not (9 <= now.hour <= 21):
        return
    date_str = now.strftime("%Y%m%d")
    conn = db()
    try:
        races = []
        for org in ORGS:
            # レース一覧は原則1日1回。空だった場合のみ3時間あけて再取得（1日数回まで）
            cached_date = get_meta(conn, "races_date_" + org)
            cached = json.loads(get_meta(conn, "races_json_" + org, "[]"))
            fetched_at = get_meta(conn, "races_fetched_" + org)
            stale_empty = (not cached and fetched_at and
                           now - datetime.fromisoformat(fetched_at) > timedelta(hours=3))
            if cached_date != date_str or stale_empty:
                try:
                    cached = fetch_races(date_str, org)
                except Exception as e:
                    print("race list error", org, e, flush=True)
                    cached = []
                set_meta(conn, "races_date_" + org, date_str)
                set_meta(conn, "races_json_" + org, json.dumps(cached, ensure_ascii=False))
                set_meta(conn, "races_fetched_" + org, now.isoformat(timespec="seconds"))
                conn.commit()
            races.extend(cached)
        for race in races:
            if not race["time"]:
                continue
            start = datetime.strptime(date_str + race["time"], "%Y%m%d%H:%M").replace(tzinfo=JST)
            seen = conn.execute("SELECT * FROM races_seen WHERE race_id=?",
                                (race["race_id"],)).fetchone()
            decided = seen["decided"] if seen else 0
            settled = seen["settled"] if seen else 0
            tries = seen["result_tries"] if seen else 0
            # 発走12分前〜2分前に買い目を決める
            if not decided and start - timedelta(minutes=12) <= now <= start - timedelta(minutes=2):
                try:
                    decide_race(conn, race, date_str)
                except Exception as e:
                    print("decide error", race["race_id"], e, flush=True)
            # 発走20分後から結果を照合（最大6回まで）
            if decided and not settled and tries < 6 and now >= start + timedelta(minutes=20):
                try:
                    settle_race(conn, race["race_id"], race.get("org", "jra"))
                except Exception as e:
                    print("settle error", race["race_id"], e, flush=True)
        # 前日以前に未確定のまま残ったレースも照合する（最大6回まで）
        for row in conn.execute(
                "SELECT rs.race_id, rs.org FROM races_seen rs WHERE rs.decided=1"
                " AND rs.settled=0 AND rs.result_tries<6 AND rs.race_date<?"
                " AND rs.race_date<>''", (date_str,)).fetchall():
            try:
                settle_race(conn, row["race_id"], row["org"] or "jra")
            except Exception as e:
                print("settle(old) error", row["race_id"], e, flush=True)
        set_meta(conn, "last_tick", now.isoformat(timespec="seconds"))
        set_meta(conn, "today_races", str(len(races)))
        conn.commit()
    finally:
        conn.close()


def scheduler():
    while True:
        try:
            tick()
        except Exception as e:
            print("tick error", e, flush=True)
        time.sleep(300)


def backtest(date_str, org="jra"):
    """過去開催日で全戦略を照合する（最終オッズで買い目を決める近似）。"""
    races = fetch_races(date_str, org)
    print("%s %s: %dレース" % (date_str, ORGS[org]["label"], len(races)))
    stats = {s["id"]: {"races": 0, "hits": 0, "staked": 0, "returned": 0} for s in STRATEGIES}
    for race in races:
        try:
            horses = fetch_odds(race["race_id"], race.get("org", "jra"))
            payout = fetch_payout(race["race_id"], org)
        except Exception as e:
            print("skip", race["race_id"], e)
            continue
        if not horses or not payout:
            print("skip(no data)", race["race_id"])
            continue
        for s in STRATEGIES:
            p = pick(s["id"], horses)
            if not p:
                continue
            bet_type, umaban = p
            st = stats[s["id"]]
            st["races"] += 1
            st["staked"] += STAKE
            ret = payout[bet_type].get(umaban, 0)
            st["returned"] += ret
            if ret > 0:
                st["hits"] += 1
    conn = db()
    for s in STRATEGIES:
        st = stats[s["id"]]
        rate = (st["returned"] / st["staked"] * 100) if st["staked"] else 0
        print("%-14s %2dレース 的中%2d 投資%5d円 払戻%6d円 回収率%.1f%%"
              % (s["name"], st["races"], st["hits"], st["staked"], st["returned"], rate))
        conn.execute("INSERT INTO backtests(race_date,strategy,races,hits,staked,returned,created_at,org)"
                     " VALUES(?,?,?,?,?,?,?,?)",
                     (date_str, s["id"], st["races"], st["hits"], st["staked"], st["returned"],
                      now_jst().isoformat(timespec="seconds"), org))
    conn.commit()
    conn.close()
    return stats


# ---------- Web画面 ----------

def summary(conn):
    rows = []
    for s in STRATEGIES:
        r = conn.execute(
            "SELECT COUNT(*) n, SUM(stake) staked, SUM(payout) returned,"
            " SUM(CASE WHEN payout>0 THEN 1 ELSE 0 END) hits FROM bets"
            " WHERE strategy=? AND status='settled'", (s["id"],)).fetchone()
        pend = conn.execute("SELECT COUNT(*) n FROM bets WHERE strategy=? AND status='pending'",
                            (s["id"],)).fetchone()["n"]
        n = r["n"] or 0
        staked = r["staked"] or 0
        returned = r["returned"] or 0
        breakdown = {}
        for org in ORGS:
            br = conn.execute(
                "SELECT COUNT(*) n, SUM(stake) staked, SUM(payout) returned FROM bets"
                " WHERE strategy=? AND status='settled' AND COALESCE(org,'jra')=?",
                (s["id"], org)).fetchone()
            bn, bst, bre = br["n"] or 0, br["staked"] or 0, br["returned"] or 0
            breakdown[org] = {"n": bn, "rate": (bre / bst * 100) if bst else None}
        rows.append({**s, "n": n, "hits": r["hits"] or 0, "staked": staked,
                     "returned": returned, "pending": pend,
                     "balance": INITIAL - staked + returned,
                     "rate": (returned / staked * 100) if staked else None,
                     "breakdown": breakdown})
    return rows


def balance_series(conn):
    """戦略ごとの残高推移（確定済みのみ、時系列）。"""
    series = {}
    for s in STRATEGIES:
        bal = INITIAL
        pts = [bal]
        for b in conn.execute(
                "SELECT stake, payout FROM bets WHERE strategy=? AND status='settled'"
                " ORDER BY race_date, race_no, id", (s["id"],)):
            bal += (b["payout"] or 0) - (b["stake"] or 0)
            pts.append(bal)
        if len(pts) > 240:  # 点が多すぎる場合は間引く（最後は必ず残す）
            step = len(pts) / 240
            pts = [pts[int(i * step)] for i in range(240)] + [pts[-1]]
        series[s["id"]] = pts
    return series


def line_chart(series):
    """残高推移の折れ線（インラインSVG、外部依存なし）。"""
    esc = html.escape
    W, H, L, R, T, B = 760, 280, 64, 12, 14, 30
    allv = [v for pts in series.values() for v in pts] or [INITIAL]
    lo, hi = min(allv), max(allv)
    pad = max(200, (hi - lo) * 0.12)
    lo, hi = lo - pad, hi + pad
    maxn = max((len(p) for p in series.values()), default=1)

    def X(i, n):
        return L + (W - L - R) * (i / (n - 1) if n > 1 else 0)

    def Y(v):
        return T + (H - T - B) * (1 - (v - lo) / (hi - lo if hi > lo else 1))

    out = ["<svg viewBox='0 0 %d %d' class=chart role=img aria-label='残高推移'>" % (W, H)]
    for v in (lo + pad, INITIAL, hi - pad):
        y = Y(v)
        dash = " stroke-dasharray='5 4'" if v == INITIAL else ""
        out.append("<line x1='%d' y1='%.1f' x2='%d' y2='%.1f' stroke='#3a3f4a' stroke-width='1'%s/>"
                   % (L, y, W - R, y, dash))
        out.append("<text x='%d' y='%.1f' fill='#9aa0a6' font-size='12' text-anchor='end'>%s</text>"
                   % (L - 6, y + 4, f"{int(round(v)):,}"))
    for s in STRATEGIES:
        pts = series[s["id"]]
        if len(pts) < 2:
            continue
        points = " ".join("%.1f,%.1f" % (X(i, maxn), Y(v)) for i, v in enumerate(pts))
        out.append("<polyline fill='none' stroke='%s' stroke-width='2.2'"
                   " stroke-linejoin='round' points='%s'/>" % (COLORS[s["id"]], points))
        out.append("<circle cx='%.1f' cy='%.1f' r='3.5' fill='%s'/>"
                   % (X(len(pts) - 1, maxn), Y(pts[-1]), COLORS[s["id"]]))
    out.append("<text x='%d' y='%d' fill='#9aa0a6' font-size='12'>開始</text>" % (L, H - 8))
    out.append("<text x='%d' y='%d' fill='#9aa0a6' font-size='12' text-anchor='end'>確定 %d件まで</text>"
               % (W - R, H - 8, maxn - 1))
    out.append("</svg>")
    legend = "".join("<span class=chip><i style='background:%s'></i>%s</span>"
                     % (COLORS[s["id"]], esc(s["name"])) for s in STRATEGIES)
    return "<div class=legend>%s</div>%s" % (legend, "".join(out))


def rate_chart(rows):
    """回収率比較の横棒（インラインSVG）。100%位置に目印。"""
    esc = html.escape
    W, row_h, L, R = 760, 34, 150, 70
    H = row_h * len(rows) + 26
    rates = [r["rate"] for r in rows if r["rate"] is not None]
    scale = max(120.0, (max(rates) * 1.08) if rates else 120.0)

    def X(v):
        return L + (W - L - R) * (v / scale)

    out = ["<svg viewBox='0 0 %d %d' class=chart role=img aria-label='回収率比較'>" % (W, H)]
    for i, r in enumerate(rows):
        y = 8 + i * row_h
        out.append("<text x='%d' y='%d' fill='#e8eaed' font-size='13' text-anchor='end'>%s</text>"
                   % (L - 8, y + 17, esc(r["name"])))
        out.append("<rect x='%d' y='%d' width='%d' height='20' rx='4' fill='#262b35'/>"
                   % (L, y, W - L - R))
        if r["rate"] is not None:
            out.append("<rect x='%d' y='%d' width='%.1f' height='20' rx='4' fill='%s'/>"
                       % (L, y, max(2, X(r["rate"]) - L), COLORS[r["id"]]))
            label = "%.1f%%" % r["rate"]
        else:
            label = "-"
        out.append("<text x='%d' y='%d' fill='#e8eaed' font-size='13'>%s</text>"
                   % (W - R + 8, y + 16, label))
    x100 = X(100)
    out.append("<line x1='%.1f' y1='4' x2='%.1f' y2='%d' stroke='#e8eaed' stroke-width='1.4'"
               " stroke-dasharray='5 4'/>" % (x100, x100, H - 18))
    out.append("<text x='%.1f' y='%d' fill='#9aa0a6' font-size='12' text-anchor='middle'>100%%</text>"
               % (x100, H - 4))
    out.append("</svg>")
    return "".join(out)


def render():
    conn = db()
    rows = summary(conn)
    series = balance_series(conn)
    bets = conn.execute("SELECT * FROM bets ORDER BY race_date DESC, race_no DESC, strategy"
                        " LIMIT 120").fetchall()
    last_tick = get_meta(conn, "last_tick", "-")
    conn.close()
    esc = html.escape
    cards = ""
    for r in rows:
        rate = "%.1f%%" % r["rate"] if r["rate"] is not None else "-"
        hit = "%.0f%%" % (r["hits"] / r["n"] * 100) if r["n"] else "-"
        color = "#4caf7d" if r["balance"] >= INITIAL else "#e57373"
        bd = " / ".join(
            "%s %s（%d件）" % (ORGS[o]["label"],
                               "%.1f%%" % r["breakdown"][o]["rate"]
                               if r["breakdown"][o]["rate"] is not None else "-",
                               r["breakdown"][o]["n"]) for o in ORGS)
        cards += ("<div class=card style='border-top:4px solid %s'>"
                  "<h3><i class=dot style='background:%s'></i>%s</h3>"
                  "<div class=desc>%s</div>"
                  "<div class=bal style='color:%s'>%s円</div>"
                  "<div>回収率 %s / 的中率 %s（%d/%d）</div>"
                  "<div class=desc>内訳: %s</div>"
                  "<div class=desc>投資 %s円・払戻 %s円・未確定 %d件</div></div>"
                  % (COLORS[r["id"]], COLORS[r["id"]], esc(r["name"]),
                     esc(r["desc"]), color, f"{r['balance']:,}",
                     rate, hit, r["hits"], r["n"], bd, f"{r['staked']:,}",
                     f"{r['returned']:,}", r["pending"]))
    names = {s["id"]: s["name"] for s in STRATEGIES}
    trs = ""
    for b in bets:
        if b["status"] == "settled":
            res = ("<span style='color:#4caf7d'>+%s円</span>" % f"{b['payout']:,}"
                   if b["payout"] > 0 else "<span style='color:#e57373'>外れ</span>")
        else:
            res = "未確定"
        org_label = ORGS.get(b["org"] or "jra", {}).get("label", "")
        trs += ("<tr><td>%s</td><td>%s %s%dR</td><td>%s</td><td>%s</td>"
                "<td>%s %d番 %s</td><td>%s倍 %d人気</td><td>%s</td></tr>"
                % (esc(b["race_date"]), esc(org_label), esc(b["place"] or ""), b["race_no"],
                   esc(b["title"] or ""), esc(names.get(b["strategy"], b["strategy"])),
                   "単勝" if b["bet_type"] == "win" else "複勝", b["umaban"],
                   esc(b["horse"] or ""), b["odds"] if b["odds"] is not None else "-",
                   b["ninki"] or 0, res))
    charts = ("<section class=panel><h2>残高推移</h2>%s</section>"
              "<section class=panel><h2>回収率の比較</h2>%s</section>"
              % (line_chart(series), rate_chart(rows)))
    return """<!DOCTYPE html><html lang=ja><head><meta charset=utf-8>
<meta name=viewport content='width=device-width,initial-scale=1'>
<meta name=color-scheme content=dark>
<title>競馬ペーパー版</title><style>
*{box-sizing:border-box}
body{font-family:-apple-system,"Hiragino Kaku Gothic ProN","Noto Sans JP",sans-serif;
 margin:0;padding:20px 16px 32px;background:#0f1115;color:#e8eaed;line-height:1.55}
main{max-width:1080px;margin:0 auto}
h1{font-size:26px;margin:0 0 8px}h2{font-size:19px;margin:26px 0 10px}
.lead{color:#c3c8cf;margin:0 0 18px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px}
.card{background:#1a1d24;border:1px solid #2b303b;border-radius:12px;padding:14px}
.card h3{margin:0 0 4px;font-size:16px;display:flex;align-items:center;gap:7px}
.dot,.chip i{display:inline-block;width:11px;height:11px;border-radius:50%%;flex:none}
.desc{color:#9aa0a6;font-size:13px}
.bal{font-size:29px;font-weight:700;margin:8px 0 4px;font-variant-numeric:tabular-nums}
.panel{background:#161a21;border:1px solid #2b303b;border-radius:12px;
 padding:6px 14px 14px;margin-top:16px}
.panel h2{margin-top:14px}
.chart{width:100%%;height:auto;display:block}
.legend{display:flex;flex-wrap:wrap;gap:8px 16px;margin:4px 0 8px}
.chip{display:inline-flex;align-items:center;gap:6px;color:#c3c8cf;font-size:13px}
.table-wrap{overflow-x:auto;background:#161a21;border:1px solid #2b303b;border-radius:12px}
table{border-collapse:collapse;width:100%%;font-size:14px;min-width:680px}
th,td{border-bottom:1px solid #2b303b;padding:7px 9px;text-align:left;white-space:nowrap}
th{background:#1f242e;color:#c3c8cf}
tr:last-child td{border-bottom:none}
details.history{margin-top:22px}
details.history summary{font-size:19px;font-weight:700;cursor:pointer;
 padding:10px 14px;background:#161a21;border:1px solid #2b303b;border-radius:12px}
details.history[open] summary{margin-bottom:10px}
.note{color:#9aa0a6;font-size:13px;margin-top:18px}
@media(max-width:560px){body{padding:14px 10px 28px}h1{font-size:22px}
 .cards{grid-template-columns:1fr 1fr}.bal{font-size:23px}
 .card{padding:11px}table{font-size:13px}}
@media(max-width:380px){.cards{grid-template-columns:1fr}}
</style></head><body><main>
<h1>競馬ペーパー版</h1>
<p class=lead>仮想資金のみ（各台10,000円・1レース100円）。実際の馬券購入・投票は一切しません。
中央競馬と地方競馬（ナイター含む）の全レースが対象です。発走12〜2分前のオッズで買い目を決め、結果確定後に払戻で照合します。最終確認: %s</p>
<div class=cards>%s</div>
%s
<details class=history><summary>履歴（%d件）</summary>
<div class=table-wrap><table><tr><th>日付</th><th>レース</th><th>レース名</th><th>戦略</th><th>買い目</th><th>オッズ</th><th>結果</th></tr>%s</table></div></details>
<p class=note>データ: netkeiba公開ページ（中央・地方）。9〜21時台に5分間隔で確認します。
競馬の控除率は約20〜25%%のため、回収率は長期的には75〜80%%程度に収まる見込みです。
20歳未満は馬券を購入できません。</p>
</main></body></html>""" % (esc(last_tick), cards, charts, len(bets),
                          trs or "<tr><td colspan=7>まだありません</td></tr>")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in ("/", "/index.html"):
            body = render().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/health":
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args):
        pass


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "backtest":
        backtest(sys.argv[2] if len(sys.argv) > 2 else now_jst().strftime("%Y%m%d"),
                 sys.argv[3] if len(sys.argv) > 3 else "jra")
        return
    if len(sys.argv) > 1 and sys.argv[1] == "once":
        tick()
        print("tick done")
        return
    threading.Thread(target=scheduler, daemon=True).start()
    print("keiba-paper on %s:%d" % (HOST, PORT), flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
