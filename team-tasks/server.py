#!/usr/bin/env python3
"""チーム共有タスク管理サーバー（PWA配信＋API）。

Python標準ライブラリのみ。データは data.json に永続化します。
使い方: python3 server.py [ポート]  （既定 8790）
"""
import hashlib
import hmac
import json
import os
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8790
BASE = os.path.dirname(os.path.abspath(__file__))
DATA_PATH = os.path.join(BASE, "data.json")
LOCK = threading.Lock()
STATUSES = ["todo", "doing", "done"]


def load():
    try:
        with open(DATA_PATH, encoding="utf-8") as f:
            d = json.load(f)
        d.setdefault("members", [])
        d.setdefault("tasks", [])
        return d
    except Exception:
        return {"members": [], "tasks": []}


def save(d):
    tmp = DATA_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, DATA_PATH)


DATA = load()

# --- 認証（合言葉）---
# auth.json（salt/hash/iterations）が server.py と同じ場所にある場合のみ有効。
# 合言葉そのものは保存しません。auth.json は Git に入れないでください。
# 一時的に認証を止めたい場合は環境変数 TEAM_TASKS_AUTH=0 で起動します
# （auth.json はそのまま残るので、付け直せば元に戻ります）。
AUTH_ENABLED = os.environ.get("TEAM_TASKS_AUTH", "1").strip().lower() not in (
    "0", "false", "off", "no")
AUTH_PATH = os.path.join(BASE, "auth.json")
AUTH = None
if AUTH_ENABLED:
    try:
        with open(AUTH_PATH, encoding="utf-8") as _f:
            AUTH = json.load(_f)
    except Exception:
        AUTH = None


def check_passphrase(pw):
    if not AUTH or not pw:
        return False
    h = hashlib.pbkdf2_hmac("sha256", str(pw).encode(),
                            bytes.fromhex(AUTH["salt"]),
                            int(AUTH.get("iterations", 200000))).hex()
    return hmac.compare_digest(h, AUTH["hash"])


def session_token():
    return hmac.new(bytes.fromhex(AUTH["hash"]), b"team-tasks-session",
                    hashlib.sha256).hexdigest()


LOGIN_HTML = r"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>チームタスク ログイン</title>
<link rel="manifest" href="/manifest.json"><link rel="icon" href="/icon.svg">
<meta name="theme-color" content="#10141c">
<style>body{margin:0;font-family:system-ui,sans-serif;background:#10141c;color:#e8ecf3;
display:flex;min-height:100vh;align-items:center;justify-content:center}
form{background:#151a26;border:1px solid #232b3f;border-radius:16px;padding:28px;width:min(88vw,340px)}
h1{font-size:20px;margin:0 0 6px}p{color:#8b94a7;font-size:14px}
input,button{font:inherit;width:100%;box-sizing:border-box;border-radius:10px;
border:1px solid #2a3247;background:#1a2030;color:#e8ecf3;padding:12px;margin-top:10px}
button{background:#2f6fed;border-color:#2f6fed;color:#fff;font-weight:700;cursor:pointer}
#err{color:#ff8a8a;min-height:1.2em}</style></head>
<body><form id="f"><h1>チームタスク</h1><p>チームの合言葉を入れてください。</p>
<input type="password" id="pw" autocomplete="current-password" required autofocus>
<p id="err"></p><button type="submit">入る</button></form>
<script>
document.getElementById('f').addEventListener('submit', async e => {
  e.preventDefault();
  const r = await fetch('/api/login', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({passphrase: document.getElementById('pw').value})});
  if (r.ok) location.href = '/';
  else document.getElementById('err').textContent = '合言葉が違います。';
});
</script></body></html>"""

MANIFEST = {
    "name": "チームタスク",
    "short_name": "チームタスク",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#10141c",
    "theme_color": "#10141c",
    "icons": [
        {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"}
    ],
}

ICON = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">
<rect width="100" height="100" rx="20" fill="#10141c"/>
<rect x="18" y="22" width="64" height="14" rx="7" fill="#4da3ff"/>
<rect x="18" y="44" width="64" height="14" rx="7" fill="#ffb84d"/>
<rect x="18" y="66" width="40" height="14" rx="7" fill="#5dd39e"/>
</svg>"""

SW = """
const CACHE = 'team-tasks-v2';
self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(['/','/manifest.json','/icon.svg'])));
  self.skipWaiting();
});
self.addEventListener('activate', e => { e.waitUntil(clients.claim()); });
self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);
  if (url.pathname.startsWith('/api/')) return; // APIは常にネットワーク
  e.respondWith(fetch(e.request).then(r => {
    const copy = r.clone();
    caches.open(CACHE).then(c => c.put(e.request, copy));
    return r;
  }).catch(() => caches.match(e.request)));
});
"""

HTML = r"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>チームタスク</title>
<link rel="manifest" href="/manifest.json">
<link rel="icon" href="/icon.svg">
<meta name="theme-color" content="#10141c">
<style>
*{box-sizing:border-box}
body{margin:0;font-family:system-ui,-apple-system,"Hiragino Sans","Noto Sans JP",sans-serif;background:#10141c;color:#e8ecf3}
header{padding:14px 16px 8px;display:flex;align-items:baseline;gap:10px;flex-wrap:wrap}
h1{font-size:20px;margin:0}
#updated{color:#8b94a7;font-size:12px}
#members{display:flex;gap:8px;flex-wrap:wrap;padding:6px 16px}
.chip{display:flex;align-items:center;gap:6px;background:#1a2030;border:1px solid #2a3247;border-radius:999px;padding:5px 12px 5px 8px;font-size:14px}
.dot{width:14px;height:14px;border-radius:50%;flex:none}
.chip .doing{color:#ffb84d;font-weight:700}
.chip button{background:none;border:none;color:#8b94a7;cursor:pointer;font-size:14px;padding:0 2px}
form.bar{display:flex;gap:8px;flex-wrap:wrap;padding:8px 16px}
input,select,button{font:inherit;border-radius:10px;border:1px solid #2a3247;background:#1a2030;color:#e8ecf3;padding:9px 12px}
input[type=text]{flex:1;min-width:160px}
input[type=color]{padding:2px;width:48px;height:42px}
button.primary{background:#2f6fed;border-color:#2f6fed;color:#fff;font-weight:700;cursor:pointer}
#board{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;padding:10px 16px 24px;align-items:start}
.col{background:#151a26;border:1px solid #232b3f;border-radius:14px;padding:10px;min-height:120px}
.col h2{font-size:15px;margin:2px 4px 10px;color:#aeb8cc}
.col.doing h2{color:#ffb84d}
.card{background:#1e2638;border:1px solid #2c3752;border-left:6px solid #888;border-radius:12px;padding:10px;margin-bottom:10px}
.col.doing .card{border-color:#8a6420;box-shadow:0 0 0 1px #8a6420}
.card .title{font-weight:700;font-size:16px;word-break:break-word}
.card .meta{display:flex;align-items:center;gap:6px;margin-top:6px;font-size:13px;color:#aeb8cc;flex-wrap:wrap}
.card .row{display:flex;gap:6px;margin-top:9px;flex-wrap:wrap}
.card select{padding:6px 8px;font-size:13px;flex:1;min-width:100px}
.card button{padding:7px 10px;font-size:13px;cursor:pointer}
.st{font-weight:700}
.st.todo{background:#2a3247}.st.doing{background:#8a6420;color:#fff}.st.done{background:#1f6b4a;color:#fff}
.del{color:#ff8a8a}
.empty{color:#5f6a80;font-size:13px;padding:6px}
details{padding:0 16px 20px;color:#aeb8cc}
@media(max-width:760px){#board{grid-template-columns:1fr}}
</style>
</head>
<body>
<header><h1>チームタスク</h1><span id="updated"></span></header>
<div id="members"></div>
<form class="bar" id="taskForm">
  <input type="text" id="taskTitle" placeholder="新しいタスク" maxlength="120" required>
  <select id="taskAssignee"></select>
  <button class="primary" type="submit">追加</button>
</form>
<main id="board"></main>
<details>
  <summary>メンバーを追加</summary>
  <form class="bar" id="memberForm">
    <input type="text" id="memberName" placeholder="名前" maxlength="30" required>
    <input type="color" id="memberColor" value="#4da3ff">
    <button class="primary" type="submit">メンバー追加</button>
  </form>
</details>
<script>
const STATUS = {todo:'未着手', doing:'やってる', done:'終わった'};
const NEXT = {todo:'doing', doing:'done', done:'todo'};
let state = {members:[], tasks:[]};
const esc = s => String(s??'').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(path, method='GET', body){
  const r = await fetch(path, {method, headers:{'Content-Type':'application/json'},
    body: body ? JSON.stringify(body) : undefined});
  if(!r.ok) throw new Error(await r.text());
  return r.json();
}
function memberOf(id){ return state.members.find(m => m.id === id); }
function render(){
  const doingCount = id => state.tasks.filter(t => t.assignee_id===id && t.status==='doing').length;
  document.getElementById('members').innerHTML = state.members.length
    ? state.members.map(m => `<span class="chip"><span class="dot" style="background:${esc(m.color)}"></span>${esc(m.name)}` +
      (doingCount(m.id) ? ` <span class="doing">▶${doingCount(m.id)}件やってる</span>` : '') +
      `<button title="メンバー削除" onclick="delMember('${m.id}')">×</button></span>`).join('')
    : '<span class="empty">メンバーがまだいません。下の「メンバーを追加」からどうぞ。</span>';
  const sel = document.getElementById('taskAssignee');
  const cur = sel.value;
  sel.innerHTML = '<option value="">担当なし</option>' + state.members.map(m =>
    `<option value="${m.id}">${esc(m.name)}</option>`).join('');
  sel.value = cur;
  document.getElementById('board').innerHTML = ['doing','todo','done'].map(st => {
    const tasks = state.tasks.filter(t => t.status === st);
    return `<section class="col ${st}"><h2>${STATUS[st]}（${tasks.length}）</h2>` +
      (tasks.length ? tasks.map(t => {
        const m = memberOf(t.assignee_id);
        return `<article class="card" style="border-left-color:${m?esc(m.color):'#555'}">
          <div class="title">${esc(t.title)}</div>
          <div class="meta">${m?`<span class="dot" style="background:${esc(m.color)}"></span>${esc(m.name)}`:'担当なし'}</div>
          <div class="row">
            <button class="st ${t.status}" onclick="cycle('${t.id}')">${STATUS[t.status]} → ${STATUS[NEXT[t.status]]}</button>
            <select onchange="assign('${t.id}', this.value)">
              <option value="">担当なし</option>
              ${state.members.map(mm=>`<option value="${mm.id}" ${mm.id===t.assignee_id?'selected':''}>${esc(mm.name)}</option>`).join('')}
            </select>
            <button class="del" onclick="delTask('${t.id}')">削除</button>
          </div></article>`;
      }).join('') : '<div class="empty">なし</div>') + '</section>';
  }).join('');
  document.getElementById('updated').textContent =
    '自動更新中・最終更新 ' + new Date().toLocaleTimeString('ja-JP');
}
async function refresh(){ try{ state = await api('/api/state'); render(); }catch(e){} }
async function cycle(id){ await api(`/api/tasks/${id}/cycle`, 'POST', {}); refresh(); }
async function assign(id, memberId){ await api(`/api/tasks/${id}/assign`, 'POST', {assignee_id: memberId || null}); refresh(); }
async function delTask(id){ if(confirm('このタスクを削除しますか？')){ await api(`/api/tasks/${id}`, 'DELETE'); refresh(); } }
async function delMember(id){ if(confirm('このメンバーを削除しますか？（担当タスクは担当なしになります）')){ await api(`/api/members/${id}`, 'DELETE'); refresh(); } }
document.getElementById('taskForm').addEventListener('submit', async e => {
  e.preventDefault();
  const title = document.getElementById('taskTitle').value.trim();
  if(!title) return;
  await api('/api/tasks', 'POST', {title, assignee_id: document.getElementById('taskAssignee').value || null});
  document.getElementById('taskTitle').value = '';
  refresh();
});
document.getElementById('memberForm').addEventListener('submit', async e => {
  e.preventDefault();
  const name = document.getElementById('memberName').value.trim();
  if(!name) return;
  await api('/api/members', 'POST', {name, color: document.getElementById('memberColor').value});
  document.getElementById('memberName').value = '';
  refresh();
});
if('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(()=>{});
refresh();
setInterval(refresh, 3000);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_body(self, body, ctype, code=200):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, obj, code=200):
        self.send_body(json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8", code)

    def authed(self):
        if not AUTH:
            return True
        # ボード等の機器用: X-Team-Token ヘッダーに合言葉
        tok = self.headers.get("X-Team-Token") or ""
        if tok and check_passphrase(tok):
            return True
        cookie = self.headers.get("Cookie") or ""
        for part in cookie.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "tt_session" and hmac.compare_digest(v, session_token()):
                return True
        return False

    def require_auth(self, path):
        # manifest / アイコン / SW は中身に秘密がないため公開（PWA追加に必要）
        if path in ("/login", "/api/login", "/manifest.json", "/icon.svg", "/sw.js"):
            return True
        if self.authed():
            return True
        if path.startswith("/api/"):
            self.send_json({"error": "unauthorized"}, 401)
        else:
            self.send_response(302)
            self.send_header("Location", "/login")
            self.send_header("Content-Length", "0")
            self.end_headers()
        return False

    def read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        path = self.path.split("?")[0]
        if not self.require_auth(path):
            return
        if path == "/login":
            if self.authed():
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self.send_body(LOGIN_HTML, "text/html; charset=utf-8")
        elif path in ("/", "/index.html"):
            self.send_body(HTML, "text/html; charset=utf-8")
        elif path == "/manifest.json":
            self.send_json(MANIFEST)
        elif path == "/sw.js":
            self.send_body(SW, "application/javascript; charset=utf-8")
        elif path == "/icon.svg":
            self.send_body(ICON, "image/svg+xml")
        elif path == "/api/state":
            with LOCK:
                self.send_json(DATA)
        elif path == "/api/board.txt":
            # ESP32ボード向け簡易形式: id|status|color|担当者|タイトル
            with LOCK:
                names = {m["id"]: m for m in DATA["members"]}
                order = {"doing": 0, "todo": 1, "done": 2}
                lines = []
                for t in sorted(DATA["tasks"], key=lambda x: order.get(x["status"], 9)):
                    m = names.get(t.get("assignee_id"))
                    lines.append("|".join([
                        t["id"], t["status"],
                        (m or {}).get("color", "#555555"),
                        (m or {}).get("name", "-"),
                        t["title"].replace("|", " ").replace("\n", " "),
                    ]))
            self.send_body("\n".join(lines) + ("\n" if lines else ""), "text/plain; charset=utf-8")
        else:
            self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        path = self.path.split("?")[0]
        if not self.require_auth(path):
            return
        body = self.read_json()
        if path == "/api/login":
            if check_passphrase(body.get("passphrase", "")):
                secure = "; Secure" if (self.headers.get("X-Forwarded-Proto") == "https") else ""
                body_b = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body_b)))
                self.send_header("Set-Cookie",
                    f"tt_session={session_token()}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax{secure}")
                self.end_headers()
                self.wfile.write(body_b)
            else:
                time.sleep(1)  # 総当たり対策の遅延
                self.send_json({"error": "bad passphrase"}, 401)
            return
        now = int(time.time())
        with LOCK:
            if path == "/api/members":
                name = str(body.get("name", "")).strip()[:30]
                if not name:
                    return self.send_json({"error": "name required"}, 400)
                m = {"id": uuid.uuid4().hex[:8], "name": name,
                     "color": str(body.get("color", "#4da3ff"))[:9],
                     "created_at": now}
                DATA["members"].append(m)
                save(DATA)
                return self.send_json(m, 201)
            if path == "/api/tasks":
                title = str(body.get("title", "")).strip()[:120]
                if not title:
                    return self.send_json({"error": "title required"}, 400)
                t = {"id": uuid.uuid4().hex[:8], "title": title,
                     "assignee_id": body.get("assignee_id") or None,
                     "status": "todo", "created_at": now, "updated_at": now}
                DATA["tasks"].append(t)
                save(DATA)
                return self.send_json(t, 201)
            parts = path.strip("/").split("/")
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "tasks":
                t = next((x for x in DATA["tasks"] if x["id"] == parts[2]), None)
                if not t:
                    return self.send_json({"error": "not found"}, 404)
                action = parts[3]
                if action == "cycle":
                    i = STATUSES.index(t["status"]) if t["status"] in STATUSES else 0
                    t["status"] = STATUSES[(i + 1) % len(STATUSES)]
                elif action == "status":
                    if body.get("status") not in STATUSES:
                        return self.send_json({"error": "bad status"}, 400)
                    t["status"] = body["status"]
                elif action == "assign":
                    t["assignee_id"] = body.get("assignee_id") or None
                else:
                    return self.send_json({"error": "not found"}, 404)
                t["updated_at"] = now
                save(DATA)
                return self.send_json(t)
            return self.send_json({"error": "not found"}, 404)

    def do_DELETE(self):
        path = self.path.split("?")[0]
        if not self.require_auth(path):
            return
        parts = path.strip("/").split("/")
        with LOCK:
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "tasks":
                before = len(DATA["tasks"])
                DATA["tasks"] = [t for t in DATA["tasks"] if t["id"] != parts[2]]
                if len(DATA["tasks"]) == before:
                    return self.send_json({"error": "not found"}, 404)
                save(DATA)
                return self.send_json({"ok": True})
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "members":
                before = len(DATA["members"])
                DATA["members"] = [m for m in DATA["members"] if m["id"] != parts[2]]
                if len(DATA["members"]) == before:
                    return self.send_json({"error": "not found"}, 404)
                for t in DATA["tasks"]:
                    if t.get("assignee_id") == parts[2]:
                        t["assignee_id"] = None
                save(DATA)
                return self.send_json({"ok": True})
            return self.send_json({"error": "not found"}, 404)


if __name__ == "__main__":
    print(f"team-tasks listening on :{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
