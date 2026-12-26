#!/usr/bin/env python3
"""shopmemo（家族用買い物メモ）サーバー（PWA配信＋API）。

Python標準ライブラリのみ。データは data.json に永続化します。
使い方: python3 server.py [ポート]  （既定 8802）

リバースプロキシでパス配下に置く場合（例: /shopmemo/）も動くよう、
画面側は相対URLを使い、サーバー側は任意の接頭辞 /shopmemo を取り除いて
処理します。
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

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8802
BASE = os.path.dirname(os.path.abspath(__file__))
DATA_PATH = os.path.join(BASE, "data.json")
LOCK = threading.Lock()
PREFIX = "/shopmemo"


def load():
    try:
        with open(DATA_PATH, encoding="utf-8") as f:
            d = json.load(f)
        d.setdefault("items", [])
        return d
    except Exception:
        return {"items": []}


def save(d):
    tmp = DATA_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, DATA_PATH)


DATA = load()

# --- 認証（家族の合言葉）---
# auth.json（salt/hash/iterations）が server.py と同じ場所にある場合のみ有効。
# 合言葉そのものは保存しません。auth.json は Git に入れないでください。
# 初回だけ入力すれば、長期間有効の Cookie で覚えます。アクセスのたびに
# 有効期限を延ばすため、使い続けている限り再入力は不要です。
COOKIE_MAX_AGE = 10 * 365 * 24 * 60 * 60  # 10年（秒）
AUTH_PATH = os.path.join(BASE, "auth.json")
AUTH = None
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
    return hmac.new(bytes.fromhex(AUTH["hash"]), b"shopmemo-session",
                    hashlib.sha256).hexdigest()


LOGIN_HTML = r"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>shopmemo ログイン</title>
<link rel="manifest" href="manifest.json"><link rel="icon" href="icon.svg">
<meta name="theme-color" content="#fff7ed">
<style>body{margin:0;font-family:system-ui,sans-serif;background:#fff7ed;color:#3f2d20;
display:flex;min-height:100vh;align-items:center;justify-content:center}
form{background:#fff;border:1px solid #f0ddc8;border-radius:16px;padding:28px;width:min(88vw,340px);
box-shadow:0 6px 24px rgba(120,72,20,.12)}
h1{font-size:22px;margin:0 0 6px}p{color:#8a6f57;font-size:14px;line-height:1.6}
input,button{font:inherit;width:100%;box-sizing:border-box;border-radius:10px;
border:1px solid #e3cdb2;background:#fffaf3;color:#3f2d20;padding:13px;margin-top:10px}
button{background:#e8730c;border-color:#e8730c;color:#fff;font-weight:700;cursor:pointer}
#err{color:#c0392b;min-height:1.2em}</style></head>
<body><form id="f"><h1>shopmemo</h1>
<input type="password" id="pw" autocomplete="current-password" required autofocus>
<p id="err"></p><button type="submit">入る</button></form>
<script>
document.getElementById('f').addEventListener('submit', async e => {
  e.preventDefault();
  const r = await fetch('api/login', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({passphrase: document.getElementById('pw').value})});
  if (r.ok) location.href = './';
  else document.getElementById('err').textContent = '合言葉が違います。';
});
</script></body></html>"""

MANIFEST = {
    "name": "shopmemo",
    "short_name": "shopmemo",
    "start_url": "./",
    "scope": "./",
    "display": "standalone",
    "background_color": "#fff7ed",
    "theme_color": "#fff7ed",
    "icons": [
        {"src": "icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"}
    ],
}

ICON = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">
<rect width="100" height="100" rx="20" fill="#fff7ed"/>
<path d="M22 30h8l6 38h40l6-28H34" fill="none" stroke="#e8730c" stroke-width="7"
 stroke-linecap="round" stroke-linejoin="round"/>
<circle cx="42" cy="80" r="6" fill="#e8730c"/><circle cx="72" cy="80" r="6" fill="#e8730c"/>
</svg>"""

SW = """
const CACHE = 'shopmemo-v1';
self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(['./','manifest.json','icon.svg'])));
  self.skipWaiting();
});
self.addEventListener('activate', e => { e.waitUntil(clients.claim()); });
self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);
  if (url.pathname.includes('/api/')) return; // APIは常にネットワーク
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
<title>shopmemo</title>
<link rel="manifest" href="manifest.json">
<link rel="icon" href="icon.svg">
<meta name="theme-color" content="#fff7ed">
<style>
*{box-sizing:border-box}
body{margin:0;font-family:system-ui,-apple-system,"Hiragino Sans","Noto Sans JP",sans-serif;
background:#fff7ed;color:#3f2d20}
main{max-width:560px;margin:0 auto;padding:16px 14px 40px}
header{display:flex;align-items:baseline;gap:10px}
h1{font-size:24px;margin:4px 0}
form#add{background:#fff;border:1px solid #f0ddc8;border-radius:16px;padding:12px;
display:grid;grid-template-columns:1fr 92px;gap:8px;margin:12px 0;
box-shadow:0 4px 16px rgba(120,72,20,.08)}
input,button{font:inherit;border-radius:10px;border:1px solid #e3cdb2;
background:#fffaf3;color:#3f2d20;padding:12px}
input{min-width:0}
#name{grid-column:1/-1;font-size:17px}
button.primary{background:#e8730c;border-color:#e8730c;color:#fff;font-weight:700;cursor:pointer}
h2{font-size:15px;color:#8a6f57;margin:18px 2px 8px}
ul{list-style:none;margin:0;padding:0}
li{background:#fff;border:1px solid #f0ddc8;border-radius:14px;padding:10px 12px;
margin-bottom:8px;display:flex;align-items:center;gap:10px}
li.done{opacity:.55}
li.done .nm{text-decoration:line-through}
.check{flex:none;width:34px;height:34px;border-radius:50%;border:2px solid #e8730c;
background:#fff;color:#fff;font-size:18px;line-height:1;cursor:pointer;padding:0}
li.done .check{background:#e8730c}
.body{flex:1;min-width:0}
.nm{font-size:17px;font-weight:600;word-break:break-word}
.sub{font-size:13px;color:#8a6f57;word-break:break-word}
.qty{flex:none;background:#fdeeda;color:#b45a06;border-radius:999px;
padding:3px 10px;font-size:13px;font-weight:700}
.del{flex:none;background:none;border:none;color:#c0392b;font-size:15px;cursor:pointer;padding:6px}
.empty{color:#a07c5c;font-size:14px;padding:10px 2px}
#clearDone{width:100%;margin-top:14px;background:#fff;color:#8a6f57;cursor:pointer}
</style>
</head>
<body>
<main>
<header><h1>shopmemo</h1></header>
<form id="add">
  <input type="text" id="name" placeholder="買うもの（例：牛乳）" maxlength="80" required>
  <input type="text" id="qty" placeholder="数量" maxlength="20">
  <input type="text" id="note" placeholder="メモ（任意）" maxlength="80">
  <button class="primary" type="submit">追加</button>
</form>
<div id="list"></div>
<button id="clearDone" hidden>買ったものをまとめて消す</button>
</main>
<script>
let state = {items:[]};
const esc = s => String(s??'').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(path, method='GET', body){
  const r = await fetch(path, {method, headers:{'Content-Type':'application/json'},
    body: body ? JSON.stringify(body) : undefined});
  if(r.status === 401){ location.href = 'login'; throw new Error('unauthorized'); }
  if(!r.ok) throw new Error(await r.text());
  return r.json();
}
function row(it){
  return `<li class="${it.done?'done':''}">
    <button class="check" title="${it.done?'未購入に戻す':'買った'}" onclick="toggle('${it.id}')">${it.done?'✓':''}</button>
    <div class="body"><div class="nm">${esc(it.name)}</div>
    ${it.note?`<div class="sub">${esc(it.note)}</div>`:''}</div>
    ${it.qty?`<span class="qty">${esc(it.qty)}</span>`:''}
    <button class="del" title="削除" onclick="del('${it.id}')">削除</button>
  </li>`;
}
function render(){
  const todo = state.items.filter(i => !i.done);
  const done = state.items.filter(i => i.done);
  document.getElementById('list').innerHTML =
    `<h2>買うもの（${todo.length}）</h2>` +
    (todo.length ? `<ul>${todo.map(row).join('')}</ul>` : '<div class="empty">まだ何もありません。上の欄から追加できます。</div>') +
    (done.length ? `<h2>買ったもの（${done.length}）</h2><ul>${done.map(row).join('')}</ul>` : '');
  document.getElementById('clearDone').hidden = !done.length;
}
async function refresh(){ try{ state = await api('api/state'); render(); }catch(e){} }
async function toggle(id){ await api(`api/items/${id}/toggle`, 'POST', {}); refresh(); }
async function del(id){ if(confirm('この品目を削除しますか？')){ await api(`api/items/${id}`, 'DELETE'); refresh(); } }
document.getElementById('add').addEventListener('submit', async e => {
  e.preventDefault();
  const name = document.getElementById('name').value.trim();
  if(!name) return;
  await api('api/items', 'POST', {name,
    qty: document.getElementById('qty').value.trim(),
    note: document.getElementById('note').value.trim()});
  document.getElementById('name').value = '';
  document.getElementById('qty').value = '';
  document.getElementById('note').value = '';
  document.getElementById('name').focus();
  refresh();
});
document.getElementById('clearDone').addEventListener('click', async () => {
  if(confirm('買ったものを全部消しますか？')){ await api('api/clear-done', 'POST', {}); refresh(); }
});
if('serviceWorker' in navigator) navigator.serviceWorker.register('sw.js').catch(()=>{});
refresh();
setInterval(refresh, 3000);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def normalize(self, raw):
        path = raw.split("?")[0]
        if path == PREFIX:
            return path, True  # 末尾スラッシュへ寄せる
        if path.startswith(PREFIX + "/"):
            path = path[len(PREFIX):]
        return path, False

    def session_cookie_header(self):
        secure = "; Secure" if (self.headers.get("X-Forwarded-Proto") == "https") else ""
        return (f"sm_session={session_token()}; Path=/; "
                f"Max-Age={COOKIE_MAX_AGE}; HttpOnly; SameSite=Lax{secure}")

    def send_body(self, body, ctype, code=200):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if getattr(self, "_renew_cookie", False):
            self.send_header("Set-Cookie", self.session_cookie_header())
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, obj, code=200):
        self.send_body(json.dumps(obj, ensure_ascii=False),
                       "application/json; charset=utf-8", code)

    def redirect(self, location):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        if getattr(self, "_renew_cookie", False):
            self.send_header("Set-Cookie", self.session_cookie_header())
        self.end_headers()

    def authed(self):
        if not AUTH:
            return True
        cookie = self.headers.get("Cookie") or ""
        for part in cookie.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "sm_session" and hmac.compare_digest(v, session_token()):
                return True
        return False

    def require_auth(self, path):
        # manifest / アイコン / SW は中身に秘密がないため公開（PWA追加に必要）
        if path in ("/login", "/api/login", "/manifest.json", "/icon.svg", "/sw.js"):
            return True
        if self.authed():
            # ログイン済みアクセスのたびに Cookie の期限を延ばす
            self._renew_cookie = bool(AUTH)
            return True
        if path.startswith("/api/"):
            self.send_json({"error": "unauthorized"}, 401)
        else:
            self.redirect("login")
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
        path, need_slash = self.normalize(self.path)
        if need_slash:
            return self.redirect(PREFIX + "/")
        if not self.require_auth(path):
            return
        if path == "/login":
            if self.authed():
                self.redirect("./")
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
        else:
            self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        path, need_slash = self.normalize(self.path)
        if need_slash:
            return self.redirect(PREFIX + "/")
        if not self.require_auth(path):
            return
        body = self.read_json()
        if path == "/api/login":
            if check_passphrase(body.get("passphrase", "")):
                body_b = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body_b)))
                # Path=/ で長期間覚える（次回からパスワード入力不要）
                self.send_header("Set-Cookie", self.session_cookie_header())
                self.end_headers()
                self.wfile.write(body_b)
            else:
                time.sleep(1)  # 総当たり対策の遅延
                self.send_json({"error": "bad passphrase"}, 401)
            return
        now = int(time.time())
        with LOCK:
            if path == "/api/items":
                name = str(body.get("name", "")).strip()[:80]
                if not name:
                    return self.send_json({"error": "name required"}, 400)
                it = {"id": uuid.uuid4().hex[:8], "name": name,
                      "qty": str(body.get("qty", "")).strip()[:20],
                      "note": str(body.get("note", "")).strip()[:80],
                      "done": False, "created_at": now, "updated_at": now}
                DATA["items"].append(it)
                save(DATA)
                return self.send_json(it, 201)
            if path == "/api/clear-done":
                before = len(DATA["items"])
                DATA["items"] = [i for i in DATA["items"] if not i["done"]]
                save(DATA)
                return self.send_json({"ok": True, "removed": before - len(DATA["items"])})
            parts = path.strip("/").split("/")
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "items" and parts[3] == "toggle":
                it = next((x for x in DATA["items"] if x["id"] == parts[2]), None)
                if not it:
                    return self.send_json({"error": "not found"}, 404)
                it["done"] = not it["done"]
                it["updated_at"] = now
                save(DATA)
                return self.send_json(it)
            return self.send_json({"error": "not found"}, 404)

    def do_DELETE(self):
        path, need_slash = self.normalize(self.path)
        if need_slash:
            return self.redirect(PREFIX + "/")
        if not self.require_auth(path):
            return
        parts = path.strip("/").split("/")
        with LOCK:
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "items":
                before = len(DATA["items"])
                DATA["items"] = [i for i in DATA["items"] if i["id"] != parts[2]]
                if len(DATA["items"]) == before:
                    return self.send_json({"error": "not found"}, 404)
                save(DATA)
                return self.send_json({"ok": True})
            return self.send_json({"error": "not found"}, 404)


if __name__ == "__main__":
    print(f"shopmemo listening on :{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
