#!/usr/bin/env python3
# ファイル置き場
# ブラウザでファイルの一覧・アップロード・ダウンロード・削除ができる軽量Webアプリ。
# Python標準ライブラリのみ、単一ファイル。
#
# 使い方:
#   python3 server.py
# 環境変数:
#   FILEBOX_PORT  ポート（既定 8801）
#   FILEBOX_HOST  待ち受けアドレス（既定 0.0.0.0）
#   FILEBOX_ROOT  公開するフォルダ（既定 ~/storage/shared）
#
# 安全のための制限:
#   - 公開フォルダの外（シンボリックリンク先を含む）へは出られない
#   - 削除はファイルと空フォルダのみ（中身のあるフォルダは消せない）
#   - 標準フォルダ（Android、DCIM、Download 等）自体は削除できない
#   - Android フォルダの中は変更（アップロード・削除・フォルダ作成）できない
# 認証は持たないため、信頼できるネットワーク内（Tailscale内など）でのみ使うこと。

import html
import json
import mimetypes
import os
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("FILEBOX_PORT", "8801"))
HOST = os.environ.get("FILEBOX_HOST", "0.0.0.0")
ROOT = os.path.realpath(
    os.path.expanduser(os.environ.get("FILEBOX_ROOT", "~/storage/shared"))
)

# 削除を禁止するトップレベルの標準フォルダ
PROTECTED_TOP = {
    "Alarms", "Android", "Audiobooks", "DCIM", "Documents", "Download",
    "Movies", "Music", "Notifications", "Pictures", "Podcasts",
    "Recordings", "Ringtones",
}
# 中身の変更も禁止するトップレベルフォルダ
READONLY_TOP = {"Android"}


def resolve(rel):
    """相対パスを公開フォルダ内の絶対パスへ変換する。外へ出る場合は None。"""
    rel = (rel or "").strip("/")
    if "\x00" in rel:
        return None
    parts = []
    for part in rel.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return None
        parts.append(part)
    target = os.path.realpath(os.path.join(ROOT, *parts)) if parts else ROOT
    if target != ROOT and os.path.commonpath([target, ROOT]) != ROOT:
        return None
    return target


def rel_of(abspath):
    rel = os.path.relpath(abspath, ROOT)
    return "" if rel == "." else rel.replace(os.sep, "/")


def valid_name(name):
    return bool(name) and name not in (".", "..") and "/" not in name \
        and "\\" not in name and "\x00" not in name


def is_readonly(rel):
    top = rel.strip("/").split("/")[0] if rel.strip("/") else ""
    return top in READONLY_TOP


def fmt_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def list_entries(abspath):
    entries = []
    with os.scandir(abspath) as it:
        for e in it:
            try:
                st = e.stat(follow_symlinks=False)
                is_dir = e.is_dir(follow_symlinks=True)
            except OSError:
                continue
            entries.append({
                "name": e.name,
                "dir": is_dir,
                "size": None if is_dir else st.st_size,
                "mtime": st.st_mtime,
            })
    entries.sort(key=lambda x: (not x["dir"], x["name"].lower()))
    return entries


MANIFEST = {
    "name": "ファイル置き場",
    "short_name": "ファイル置き場",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#111418",
    "theme_color": "#111418",
    "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
}

ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">
<rect width="100" height="100" rx="20" fill="#1c2530"/>
<path d="M18 30a6 6 0 0 1 6-6h18l8 10h26a6 6 0 0 1 6 6v30a6 6 0 0 1-6 6H24a6 6 0 0 1-6-6z" fill="#ffb84d"/>
</svg>"""

SW_JS = """self.addEventListener('install', e => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(clients.claim()));
self.addEventListener('fetch', e => {});"""

CSS = """
*{box-sizing:border-box}
body{margin:0;font-family:-apple-system,'Hiragino Sans','Noto Sans JP',sans-serif;
background:#111418;color:#e8ecf1;padding:20px 16px 40px}
.wrap{max-width:720px;margin:0 auto}
h1{font-size:22px;margin:8px 0 4px}
.crumbs{color:#9aa7b4;font-size:14px;margin:0 0 16px;word-break:break-all}
.crumbs a{color:#4da3ff;text-decoration:none}
.drop{border:2px dashed #2b3644;border-radius:14px;padding:22px 16px;text-align:center;
color:#9aa7b4;margin:0 0 14px;background:#161c23}
.drop.over{border-color:#4da3ff;color:#e8ecf1}
.drop button{background:#4da3ff;color:#fff;border:0;border-radius:10px;
font-size:15px;font-weight:600;padding:11px 22px;margin-top:10px;cursor:pointer}
.bar{display:flex;gap:10px;margin:0 0 14px}
.bar button{background:#1c2530;color:#e8ecf1;border:1px solid #2b3644;border-radius:10px;
font-size:14px;padding:10px 16px;cursor:pointer}
#status{color:#3ddc97;font-size:14px;min-height:20px;margin:0 0 10px}
.row{display:flex;align-items:center;gap:12px;background:#1c2530;border:1px solid #2b3644;
border-radius:12px;padding:12px 14px;margin:0 0 8px}
.icon{font-size:20px;flex:none;width:26px;text-align:center}
.main{flex:1;min-width:0}
.name{font-size:15px;word-break:break-all}
.name a{color:inherit;text-decoration:none}
.meta{color:#9aa7b4;font-size:12px;margin-top:2px}
.act{flex:none;display:flex;gap:8px}
.act a,.act button{background:#232f3d;color:#e8ecf1;border:1px solid #2b3644;
border-radius:9px;font-size:13px;padding:8px 12px;text-decoration:none;cursor:pointer}
.act button{color:#ff6b81}
.empty{color:#9aa7b4;text-align:center;padding:28px 0}
"""

JS = """
const cur = document.body.dataset.path;
const statusEl = document.getElementById('status');
function setStatus(t){ statusEl.textContent = t; }
async function uploadFiles(files){
  for(const f of files){
    setStatus('アップロード中: ' + f.name);
    const url = '/api/upload?path=' + encodeURIComponent(cur)
      + '&name=' + encodeURIComponent(f.name);
    try{
      const r = await fetch(url, {method:'POST', body:f});
      const j = await r.json();
      if(!r.ok) throw new Error(j.error || r.status);
      setStatus('完了: ' + j.name);
    }catch(e){ setStatus('失敗: ' + f.name + ' (' + e.message + ')'); return; }
  }
  location.reload();
}
const drop = document.getElementById('drop');
const input = document.getElementById('fileinput');
document.getElementById('pick').addEventListener('click', () => input.click());
input.addEventListener('change', () => uploadFiles(input.files));
['dragenter','dragover'].forEach(ev => drop.addEventListener(ev, e => {
  e.preventDefault(); drop.classList.add('over');
}));
['dragleave','drop'].forEach(ev => drop.addEventListener(ev, e => {
  e.preventDefault(); drop.classList.remove('over');
}));
drop.addEventListener('drop', e => uploadFiles(e.dataTransfer.files));
async function del(rel, name){
  if(!confirm('「' + name + '」を削除しますか？')) return;
  const r = await fetch('/api/delete', {method:'POST',
    headers:{'Content-Type':'application/json'}, body:JSON.stringify({path:rel})});
  const j = await r.json().catch(() => ({}));
  if(r.ok) location.reload(); else setStatus('削除できません: ' + (j.error || r.status));
}
async function mkdir(){
  const name = prompt('新しいフォルダ名');
  if(!name) return;
  const r = await fetch('/api/mkdir', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({path:cur, name:name})});
  const j = await r.json().catch(() => ({}));
  if(r.ok) location.reload(); else setStatus('作成できません: ' + (j.error || r.status));
}
"""


def page(title, body, path=""):
    return f"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<link rel="manifest" href="/manifest.json">
<meta name="theme-color" content="#111418">
<style>{CSS}</style></head>
<body data-path="{html.escape(path, quote=True)}"><div class="wrap">{body}</div>
<script>{JS}</script>
<script>if('serviceWorker' in navigator){{navigator.serviceWorker.register('/sw.js').catch(()=>{{}});}}</script>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_body(self, body, ctype="text/html; charset=utf-8", code=200, extra=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, obj, code=200):
        self.send_body(json.dumps(obj, ensure_ascii=False),
                       "application/json; charset=utf-8", code)

    def read_json(self):
        length = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(length) or b"{}")

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/":
            self.index(qs.get("path", [""])[0])
        elif parsed.path == "/api/list":
            self.api_list(qs.get("path", [""])[0])
        elif parsed.path == "/download":
            self.download(qs.get("path", [""])[0])
        elif parsed.path == "/manifest.json":
            self.send_body(json.dumps(MANIFEST, ensure_ascii=False),
                           "application/json")
        elif parsed.path == "/icon.svg":
            self.send_body(ICON_SVG, "image/svg+xml")
        elif parsed.path == "/sw.js":
            self.send_body(SW_JS, "application/javascript")
        else:
            self.send_json({"error": "見つかりません"}, 404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        try:
            if parsed.path == "/api/upload":
                self.upload(qs.get("path", [""])[0], qs.get("name", [""])[0])
            elif parsed.path == "/api/delete":
                self.delete(self.read_json().get("path", ""))
            elif parsed.path == "/api/mkdir":
                body = self.read_json()
                self.mkdir(body.get("path", ""), body.get("name", ""))
            else:
                self.send_json({"error": "見つかりません"}, 404)
        except (ValueError, json.JSONDecodeError):
            self.send_json({"error": "リクエストが不正です"}, 400)

    def index(self, rel):
        abspath = resolve(rel)
        if abspath is None or not os.path.isdir(abspath):
            self.send_body(page("見つかりません",
                                "<h1>フォルダが見つかりません</h1>"), code=404)
            return
        rel = rel_of(abspath)
        crumbs = ['<a href="/">トップ</a>']
        acc = ""
        for part in rel.split("/") if rel else []:
            acc = f"{acc}/{part}" if acc else part
            crumbs.append(
                f'<a href="/?path={urllib.parse.quote(acc)}">{html.escape(part)}</a>'
            )
        rows = []
        if rel:
            parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
            rows.append(
                f'<div class="row"><span class="icon">↩</span>'
                f'<span class="main"><div class="name">'
                f'<a href="/?path={urllib.parse.quote(parent)}">上のフォルダへ</a>'
                f"</div></span></div>"
            )
        for e in list_entries(abspath):
            erel = f"{rel}/{e['name']}" if rel else e["name"]
            q = urllib.parse.quote(erel)
            when = time.strftime("%Y/%m/%d %H:%M", time.localtime(e["mtime"]))
            if e["dir"]:
                icon, meta = "📁", when
                name_html = f'<a href="/?path={q}">{html.escape(e["name"])}</a>'
                act = ""
            else:
                icon, meta = "📄", f"{fmt_size(e['size'])} ・ {when}"
                name_html = html.escape(e["name"])
                act = f'<a href="/download?path={q}">保存</a>'
            if not is_readonly(erel) and not (
                "/" not in erel and erel in PROTECTED_TOP
            ):
                act += (
                    f'<button onclick="del('
                    f'{html.escape(json.dumps(erel), quote=True)},'
                    f'{html.escape(json.dumps(e["name"]), quote=True)})">'
                    "削除</button>"
                )
            rows.append(
                f'<div class="row"><span class="icon">{icon}</span>'
                f'<span class="main"><div class="name">{name_html}</div>'
                f'<div class="meta">{meta}</div></span>'
                f'<span class="act">{act}</span></div>'
            )
        if not rows:
            rows.append('<p class="empty">ファイルがありません</p>')
        body = (
            "<h1>ファイル置き場</h1>"
            f'<p class="crumbs">{" / ".join(crumbs)}</p>'
            '<div class="drop" id="drop">ここにファイルをドラッグ＆ドロップ'
            '<br><button id="pick" type="button">ファイルを選ぶ</button>'
            '<input type="file" id="fileinput" multiple hidden></div>'
            '<div class="bar"><button type="button" onclick="mkdir()">'
            "新しいフォルダ</button></div>"
            '<p id="status"></p>'
            + "".join(rows)
        )
        self.send_body(page("ファイル置き場", body, rel))

    def api_list(self, rel):
        abspath = resolve(rel)
        if abspath is None or not os.path.isdir(abspath):
            self.send_json({"error": "フォルダが見つかりません"}, 404)
            return
        self.send_json({"path": rel_of(abspath), "entries": list_entries(abspath)})

    def download(self, rel):
        abspath = resolve(rel)
        if abspath is None or not os.path.isfile(abspath):
            self.send_json({"error": "ファイルが見つかりません"}, 404)
            return
        name = os.path.basename(abspath)
        ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
        size = os.path.getsize(abspath)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header(
            "Content-Disposition",
            "attachment; filename*=UTF-8''" + urllib.parse.quote(name),
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        with open(abspath, "rb") as f:
            while True:
                chunk = f.read(256 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def upload(self, rel, name):
        abspath = resolve(rel)
        if abspath is None or not os.path.isdir(abspath):
            self.send_json({"error": "フォルダが見つかりません"}, 404)
            return
        if is_readonly(rel):
            self.send_json({"error": "このフォルダには保存できません"}, 403)
            return
        name = os.path.basename(name or "")
        if not valid_name(name):
            self.send_json({"error": "ファイル名が不正です"}, 400)
            return
        # 同名があれば上書きせず、名前を変えて保存する
        stem, ext = os.path.splitext(name)
        candidate, n = name, 1
        while os.path.lexists(os.path.join(abspath, candidate)):
            candidate = f"{stem} ({n}){ext}"
            n += 1
        dest = os.path.join(abspath, candidate)
        length = int(self.headers.get("Content-Length", 0))
        remaining = length
        try:
            with open(dest, "xb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
        except OSError as e:
            try:
                os.remove(dest)
            except OSError:
                pass
            self.send_json({"error": f"保存に失敗しました: {e.strerror or e}"}, 500)
            return
        if remaining > 0:
            os.remove(dest)
            self.send_json({"error": "アップロードが途中で切れました"}, 400)
            return
        self.send_json({"ok": True, "name": candidate})

    def delete(self, rel):
        abspath = resolve(rel)
        if abspath is None or abspath == ROOT or not os.path.lexists(abspath):
            self.send_json({"error": "対象が見つかりません"}, 404)
            return
        rel = rel_of(abspath)
        if is_readonly(rel):
            self.send_json({"error": "このフォルダの中は削除できません"}, 403)
            return
        if "/" not in rel and rel in PROTECTED_TOP:
            self.send_json({"error": "標準フォルダは削除できません"}, 403)
            return
        try:
            if os.path.isdir(abspath) and not os.path.islink(abspath):
                os.rmdir(abspath)  # 空フォルダのみ
            else:
                os.remove(abspath)
        except OSError as e:
            msg = ("中身のあるフォルダは削除できません"
                   if e.errno in (39, 66) else f"削除に失敗しました: {e.strerror or e}")
            self.send_json({"error": msg}, 400)
            return
        self.send_json({"ok": True})

    def mkdir(self, rel, name):
        abspath = resolve(rel)
        if abspath is None or not os.path.isdir(abspath):
            self.send_json({"error": "フォルダが見つかりません"}, 404)
            return
        if is_readonly(rel):
            self.send_json({"error": "このフォルダには作成できません"}, 403)
            return
        if not valid_name(name):
            self.send_json({"error": "フォルダ名が不正です"}, 400)
            return
        try:
            os.mkdir(os.path.join(abspath, name))
        except FileExistsError:
            self.send_json({"error": "同じ名前が既にあります"}, 409)
            return
        except OSError as e:
            self.send_json({"error": f"作成に失敗しました: {e.strerror or e}"}, 500)
            return
        self.send_json({"ok": True})


if __name__ == "__main__":
    if not os.path.isdir(ROOT):
        raise SystemExit(f"公開フォルダがありません: {ROOT}")
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    print(f"file-box listening on {HOST}:{PORT} root={ROOT}", flush=True)
    server.serve_forever()
