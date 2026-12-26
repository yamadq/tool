#!/usr/bin/env python3
# アプリ入口ページ（ハブ）
# 自分用のアプリ一覧。タップで各アプリへ飛ぶ。アプリごとに合言葉ゲートを設定できる。
# Python標準ライブラリのみ、単一ファイル。
#
# 使い方:
#   python3 server.py                 # 起動（既定ポート8800、環境変数 HUB_PORT で変更可）
#   python3 server.py set-pass <id>   # アプリに合言葉を設定（標準入力から読む）
#   python3 server.py clear-pass <id> # 合言葉を解除
#   python3 server.py list            # アプリ一覧とゲート状態を表示
#
# 設定は同じフォルダの hub_config.json。無ければ既定値で自動生成する。
# 合言葉はPBKDF2ハッシュのみ保存し、平文は保存しない。
# 注意: ゲートはハブ経由の入口を守るもので、各アプリのURLへ直接アクセスすることまでは
#       防げない。アプリ自体の認証（WebDAV等）とは別物。

import hashlib
import hmac
import html
import json
import os
import secrets
import socket
import sys
import threading
import urllib.request
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "hub_config.json")
PORT = int(os.environ.get("HUB_PORT", "8800"))
COOKIE_MAX_AGE = 30 * 24 * 3600  # 30日
CONFIG_LOCK = threading.Lock()

DEFAULT_APPS = [
    {
        "id": "desk-performance",
        "genre": "トレード・記録",
        "name": "Overnight Desk 成績",
        "desc": "残高の推移・日ごとの損益・勝率・取引履歴",
        "port": 8804,
        "path": "/",
        "gate": False,
    },
    {
        "id": "battery",
        "genre": "監視・状態",
        "name": "温度・電池",
        "desc": "バッテリー温度と残量、直近24時間の推移",
        "port": 8803,
        "path": "/",
        "gate": False,
    },
    {
        "id": "filebox",
        "genre": "ファイル",
        "name": "ファイル置き場",
        "desc": "ブラウザでアップロード・ダウンロード（共有ストレージ）",
        "port": 8801,
        "path": "/",
        "gate": False,
    },
    {
        "id": "teamtasks",
        "genre": "日常",
        "name": "チームタスク",
        "desc": "誰がどれをやっているかが見えるタスク管理",
        "port": 8790,
        "path": "/",
        "gate": False,
    },
    {
        "id": "shopmemo",
        "genre": "日常",
        "name": "shopmemo",
        "desc": "家族の買い物メモ",
        "port": 8802,
        "path": "/",
        "gate": False,
    },
    {
        "id": "uptimekuma",
        "genre": "監視・状態",
        "name": "Uptime Kuma",
        "desc": "常駐アプリの稼働監視・落ちたら通知",
        "port": 8806,
        "path": "/",
        "gate": False,
    },
    {
        "id": "keiba",
        "genre": "トレード・記録",
        "name": "競馬ペーパー版",
        "desc": "仮想資金で戦略5台の回収率・的中率を記録",
        "port": 8807,
        "path": "/",
        "gate": False,
    },
    {
        "id": "saihaza",
        "genre": "ゲーム",
        "name": "リアル災ハザ",
        "desc": "1〜4人マルチの災害ハザードゲーム",
        "port": 8780,
        "path": "/",
        "gate": False,
    },
    {
        "id": "webdav",
        "genre": "ファイル",
        "name": "WebDAV",
        "desc": "共有ストレージ（PCのZドライブ等から接続）",
        "port": 8080,
        "path": "/",
        "gate": False,
    },
    {
        "id": "music",
        "genre": "メディア",
        "name": "音楽プレイヤー",
        "desc": "Android端末で音楽を再生（Bluetooth出力対応）",
        "port": 8808,
        "path": "/",
        "gate": False,
    },
]

# ジャンルの表示順（ここにないジャンルは後ろに名前順で並ぶ）。
# ジャンルは固定ではなく、画面の並び替えモードで自由に変更・追加できる。
GENRE_ORDER = ["日常", "メディア", "ゲーム", "ファイル", "監視・状態", "トレード・記録"]
# 設定に genre が無い既存アプリへの既定の割り当て（id基準）。
DEFAULT_GENRES = {app["id"]: app["genre"] for app in DEFAULT_APPS}
FALLBACK_GENRE = "その他"


def app_genre(app):
    genre = (app.get("genre") or "").strip()
    return genre or DEFAULT_GENRES.get(app["id"], FALLBACK_GENRE)


def genre_sort_key(genre):
    if genre in GENRE_ORDER:
        return (0, GENRE_ORDER.index(genre), "")
    return (1, 0, genre)


def load_config():
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
    else:
        cfg = {"secret": secrets.token_hex(32), "apps": DEFAULT_APPS}
        save_config(cfg)
    if "secret" not in cfg:
        cfg["secret"] = secrets.token_hex(32)
        save_config(cfg)
    return cfg


def save_config(cfg):
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass


def hash_passphrase(passphrase, salt_hex=None, iterations=200_000):
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", passphrase.encode(), salt, iterations)
    return {"salt": salt.hex(), "hash": digest.hex(), "iterations": iterations}


def verify_passphrase(passphrase, stored):
    cand = hash_passphrase(passphrase, stored["salt"], stored["iterations"])
    return hmac.compare_digest(cand["hash"], stored["hash"])


def cookie_value(cfg, app_id):
    return hmac.new(cfg["secret"].encode(), app_id.encode(), hashlib.sha256).hexdigest()


def check_status(host, port):
    """アプリが応答するか確認する。HTTP応答（認証エラー含む）があれば稼働中。"""
    try:
        req = urllib.request.Request(f"http://{host}:{port}/", method="GET")
        with urllib.request.urlopen(req, timeout=2) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code  # 401等でも「動いている」
    except Exception:
        # HTTPで駄目でもTCP接続できれば稼働中とみなす
        try:
            with socket.create_connection((host, port), timeout=2):
                return 0
        except Exception:
            return None


MANIFEST = {
    "name": "アプリ入口",
    "short_name": "アプリ入口",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#111418",
    "theme_color": "#111418",
    "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
}

ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">
<rect width="100" height="100" rx="20" fill="#1c2530"/>
<rect x="18" y="18" width="28" height="28" rx="7" fill="#4da3ff"/>
<rect x="54" y="18" width="28" height="28" rx="7" fill="#3ddc97"/>
<rect x="18" y="54" width="28" height="28" rx="7" fill="#ffb84d"/>
<rect x="54" y="54" width="28" height="28" rx="7" fill="#ff6b81"/>
</svg>"""

SW_JS = """self.addEventListener('install', e => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(clients.claim()));
self.addEventListener('fetch', e => {});"""

PAGE_CSS = """
*{box-sizing:border-box}
body{margin:0;font-family:-apple-system,'Hiragino Sans','Noto Sans JP',sans-serif;
background:#111418;color:#e8ecf1;padding:20px 16px 40px}
.wrap{max-width:560px;margin:0 auto}
h1{font-size:22px;margin:8px 0 4px}
.sub{color:#9aa7b4;font-size:13px;margin:0 0 20px}
.card{background:#1c2530;border:1px solid #2b3644;border-radius:14px;
padding:16px;margin:0 0 12px}
.card-link{display:flex;align-items:center;gap:14px;text-decoration:none;color:inherit}
.card-link:active{opacity:.75}
.copy-row{display:flex;align-items:center;gap:10px;margin-top:12px;padding-top:12px;
border-top:1px solid #2b3644}
.public{color:#3ddc97;font-size:12px;flex:none}
button.copy{width:auto;font-size:13px;padding:8px 14px;border-radius:8px;
background:#2b3644;color:#e8ecf1;font-weight:600;cursor:pointer}
button.copy:active{background:#35455a}
.copied{color:#3ddc97;font-size:13px}
.dot{width:12px;height:12px;border-radius:50%;flex:none;background:#5a6a7a}
.dot.on{background:#3ddc97}
.dot.off{background:#ff6b81}
.name{font-size:17px;font-weight:600}
.desc{color:#9aa7b4;font-size:13px;margin-top:3px}
.meta{margin-left:auto;text-align:right;flex:none}
.port{color:#9aa7b4;font-size:12px}
.lock{color:#ffb84d;font-size:12px;margin-top:3px}
.state{font-size:12px;margin-top:3px;color:#9aa7b4}
form{background:#1c2530;border:1px solid #2b3644;border-radius:14px;padding:20px}
input[type=password]{width:100%;font-size:17px;padding:12px;border-radius:10px;
border:1px solid #2b3644;background:#111418;color:#e8ecf1;margin:12px 0}
button{width:100%;font-size:16px;padding:13px;border:0;border-radius:10px;
background:#4da3ff;color:#fff;font-weight:600}
.err{color:#ff6b81;font-size:14px}
a.back{color:#4da3ff;font-size:14px}
.toolbar{display:flex;align-items:center;gap:10px;margin:0 0 16px}
button.reorder-toggle{width:auto;font-size:14px;padding:9px 16px;border-radius:9px;
background:#2b3644;color:#e8ecf1;font-weight:600;cursor:pointer}
button.reorder-toggle:active{background:#35455a}
body.editing button.reorder-toggle{background:#4da3ff;color:#fff}
.reorder-hint{color:#9aa7b4;font-size:13px;display:none}
body.editing .reorder-hint{display:inline}
.save-state{color:#3ddc97;font-size:13px}
.card{position:relative}
body.editing .card{border-color:#4da3ff}
body.editing .card-link{pointer-events:none}
.reorder-controls{display:none;align-items:center;gap:8px;margin-top:12px;
padding-top:12px;border-top:1px solid #2b3644}
body.editing .reorder-controls{display:flex}
.drag-handle{flex:none;width:44px;height:40px;display:flex;align-items:center;
justify-content:center;border-radius:9px;background:#2b3644;color:#e8ecf1;
font-size:20px;cursor:grab;touch-action:none;user-select:none;-webkit-user-select:none}
.drag-handle:active{cursor:grabbing;background:#35455a}
button.move{width:44px;height:40px;flex:none;font-size:17px;padding:0;border-radius:9px;
background:#2b3644;color:#e8ecf1;font-weight:600;cursor:pointer}
button.move:active{background:#35455a}
button.move:disabled{opacity:.35;cursor:default}
.reorder-label{color:#9aa7b4;font-size:13px}
.card.dragging{opacity:.85;border-color:#3ddc97;z-index:2}

.genre-filter{display:flex;gap:8px;overflow-x:auto;padding:2px 0 10px;margin:0 0 6px;
-webkit-overflow-scrolling:touch;scrollbar-width:none}
.genre-filter::-webkit-scrollbar{display:none}
button.chip{width:auto;flex:none;font-size:13px;padding:8px 14px;border-radius:999px;
background:#2b3644;color:#e8ecf1;font-weight:600;cursor:pointer}
button.chip.active{background:#4da3ff;color:#fff}
.genre-section{margin:0 0 6px}
.genre-title{font-size:15px;font-weight:700;color:#c7d2de;margin:18px 2px 10px;
display:flex;align-items:center;gap:8px}
.genre-title .count{color:#9aa7b4;font-size:12px;font-weight:600}
.genre-badge{display:inline-block;font-size:11px;color:#9fd0ff;background:#22344a;
border-radius:999px;padding:2px 9px;margin-top:6px}
.genre-edit{display:none;flex-wrap:wrap;align-items:center;gap:8px;margin-top:12px;
padding-top:12px;border-top:1px solid #2b3644}
body.editing .genre-edit{display:flex}
.genre-edit label{color:#9aa7b4;font-size:13px}
.genre-edit select,.genre-edit input[type=text]{font-size:14px;padding:9px 10px;
border-radius:9px;border:1px solid #2b3644;background:#111418;color:#e8ecf1}
.genre-edit input[type=text]{width:130px}
button.genre-add{width:auto;font-size:13px;padding:9px 14px;border-radius:9px;
background:#2b3644;color:#e8ecf1;font-weight:600;cursor:pointer}
.genre-msg{color:#3ddc97;font-size:13px}
.card.hidden,.genre-section.hidden{display:none}
/* 表示/非表示: 非表示のジャンル・アプリは通常表示では消え、編集モードでのみ薄く見える */
body:not(.editing) .genre-section.genre-hidden{display:none}
body:not(.editing) .card.app-hidden{display:none}
body:not(.editing) button.chip.chip-hidden{display:none}
body.editing .genre-section.genre-hidden{opacity:.55}
body.editing .card.app-hidden{opacity:.55}
.hidden-badge{display:none;font-size:11px;color:#ffb84d;background:#3a2f1a;
border-radius:999px;padding:2px 9px}
body.editing .genre-hidden .hidden-badge,
body.editing .card.app-hidden .hidden-badge{display:inline-block}
.genre-head-edit{display:none;flex-wrap:wrap;align-items:center;gap:8px;
margin:0 2px 10px}
body.editing .genre-head-edit{display:flex}
.genre-head-edit label{color:#9aa7b4;font-size:13px}
.genre-head-edit input[type=text]{font-size:14px;padding:9px 10px;width:150px;
border-radius:9px;border:1px solid #2b3644;background:#111418;color:#e8ecf1}
button.small{width:auto;font-size:13px;padding:9px 14px;border-radius:9px;
background:#2b3644;color:#e8ecf1;font-weight:600;cursor:pointer}
button.small:active{background:#35455a}
"""


def page(title, body):
    return f"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<link rel="manifest" href="/manifest.json">
<meta name="theme-color" content="#111418">
<style>{PAGE_CSS}</style></head>
<body><div class="wrap">{body}</div>
<script>if('serviceWorker' in navigator){{navigator.serviceWorker.register('/sw.js').catch(()=>{{}});}}</script>
</body></html>"""



INDEX_JS = """<script>
async function refresh(){
  try{
    const r = await fetch('/api/status'); const s = await r.json();
    for(const id in s){
      const d=document.getElementById('dot-'+id), t=document.getElementById('state-'+id);
      if(d) d.className='dot '+(s[id].up?'on':'off');
      if(t) t.textContent=s[id].up?'稼働中':'応答なし';
    }
  }catch(e){}
}
setInterval(refresh,10000);
async function copyUrl(text){
  try{
    if(navigator.clipboard && window.isSecureContext){
      await navigator.clipboard.writeText(text); return true;
    }
  }catch(e){}
  const ta=document.createElement('textarea');
  ta.value=text; ta.style.position='fixed'; ta.style.opacity='0';
  document.body.appendChild(ta); ta.focus(); ta.select();
  let ok=false;
  try{ ok=document.execCommand('copy'); }catch(e){}
  ta.remove();
  return ok;
}
document.querySelectorAll('button.copy').forEach(btn=>{
  btn.addEventListener('click', async ()=>{
    const msg=btn.parentElement.querySelector('.copied');
    const ok=await copyUrl(btn.dataset.url);
    if(msg) msg.textContent=ok?'コピーしました':'コピーできませんでした';
    btn.textContent=ok?'コピー済み':'URLコピー';
    setTimeout(()=>{
      if(msg) msg.textContent='';
      btn.textContent='URLコピー';
    },2000);
  });
});
// --- ジャンル絞り込み ---
const filterBox=document.getElementById('genreFilter');
filterBox.addEventListener('click',e=>{
  const chip=e.target.closest('button.chip');
  if(!chip) return;
  filterBox.querySelectorAll('button.chip').forEach(c=>c.classList.remove('active'));
  chip.classList.add('active');
  const f=chip.dataset.filter;
  document.querySelectorAll('.genre-section').forEach(sec=>{
    sec.classList.toggle('hidden', !!f && sec.dataset.genre!==f);
  });
});
// --- ジャンル変更・追加（サーバー側に保存、次回も残る） ---
async function saveGenre(id, genre, msgEl){
  if(msgEl) msgEl.textContent='保存中…';
  try{
    const r=await fetch('/api/genre',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({id, genre})});
    const s=await r.json();
    if(r.ok&&s.ok){
      if(msgEl) msgEl.textContent='保存しました';
      try{sessionStorage.setItem('hubEditing','1');}catch(e){} setTimeout(()=>location.reload(), 400);
      return true;
    }
  }catch(e){}
  if(msgEl) msgEl.textContent='保存できませんでした';
  return false;
}
document.querySelectorAll('select.genre-select').forEach(sel=>{
  sel.addEventListener('change',()=>{
    const msg=sel.closest('.genre-edit').querySelector('.genre-msg');
    saveGenre(sel.dataset.id, sel.value, msg);
  });
});
document.querySelectorAll('button.genre-add').forEach(btn=>{
  btn.addEventListener('click',()=>{
    const box=btn.closest('.genre-edit');
    const input=box.querySelector('input.genre-new');
    const sel=box.querySelector('select.genre-select');
    const msg=box.querySelector('.genre-msg');
    const genre=input.value.trim();
    if(!genre){ msg.textContent='ジャンル名を入れてください'; return; }
    saveGenre(sel.dataset.id, genre, msg);
  });
});
// --- ジャンル名変更・表示/非表示（サーバー側に保存、次回も残る） ---
async function postJson(url, payload, msgEl){
  if(msgEl) msgEl.textContent='保存中…';
  try{
    const r=await fetch(url,{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify(payload)});
    const s=await r.json();
    if(r.ok&&s.ok){
      if(msgEl) msgEl.textContent='保存しました';
      try{sessionStorage.setItem('hubEditing','1');}catch(e){} setTimeout(()=>location.reload(), 400);
      return true;
    }
  }catch(e){}
  if(msgEl) msgEl.textContent='保存できませんでした';
  return false;
}
document.querySelectorAll('button.genre-rename').forEach(btn=>{
  btn.addEventListener('click',()=>{
    const box=btn.closest('.genre-head-edit');
    const input=box.querySelector('input.genre-rename-input');
    const msg=box.querySelector('.genre-msg');
    const to=input.value.trim();
    if(!to){ msg.textContent='新しいジャンル名を入れてください'; return; }
    if(to===btn.dataset.genre){ msg.textContent='同じ名前です'; return; }
    postJson('/api/genre-rename',{from:btn.dataset.genre,to},msg);
  });
});
document.querySelectorAll('button.genre-visibility').forEach(btn=>{
  btn.addEventListener('click',()=>{
    const box=btn.closest('.genre-head-edit');
    const msg=box.querySelector('.genre-msg');
    postJson('/api/genre-visibility',
      {genre:btn.dataset.genre,hidden:btn.dataset.hidden!=='1'},msg);
  });
});
document.querySelectorAll('button.app-visibility').forEach(btn=>{
  btn.addEventListener('click',()=>{
    const msg=btn.closest('.genre-edit').querySelector('.genre-msg');
    postJson('/api/app-visibility',
      {id:btn.dataset.id,hidden:btn.dataset.hidden!=='1'},msg);
  });
});
// --- 一覧の並び替え（ドラッグ／上下ボタン、順序はサーバー側に保存） ---
const cardsBox=document.getElementById('cards');
const toggleBtn=document.getElementById('reorderToggle');
const saveState=document.getElementById('saveState');
let saveTimer=null;
function cardList(){ return [...cardsBox.querySelectorAll('.card')]; }
function updateMoveButtons(){
  const list=cardList();
  list.forEach((card,i)=>{
    card.querySelector('.move-up').disabled=(i===0);
    card.querySelector('.move-down').disabled=(i===list.length-1);
  });
}
async function saveOrder(){
  const order=cardList().map(c=>c.dataset.id);
  saveState.textContent='保存中…';
  try{
    const r=await fetch('/api/order',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({order})});
    const s=await r.json();
    saveState.textContent=(r.ok&&s.ok)?'保存しました':'保存できませんでした';
  }catch(e){
    saveState.textContent='保存できませんでした';
  }
  clearTimeout(saveTimer);
  saveTimer=setTimeout(()=>{ saveState.textContent=''; },2500);
}
toggleBtn.addEventListener('click',()=>{
  const editing=document.body.classList.toggle('editing');
  toggleBtn.textContent=editing?'完了':'並び替え・ジャンル編集';
  updateMoveButtons();
});
cardsBox.addEventListener('click',e=>{
  const btn=e.target.closest('button.move');
  if(!btn||btn.disabled) return;
  const card=btn.closest('.card');
  const list=cardList();
  const i=list.indexOf(card);
  if(btn.classList.contains('move-up')&&i>0){
    const prev=list[i-1];
    prev.parentElement.insertBefore(card,prev);
  }else if(btn.classList.contains('move-down')&&i<list.length-1){
    const next=list[i+1];
    next.parentElement.insertBefore(card,next.nextSibling);
  }else{
    return;
  }
  // 別のジャンルのセクションへ移ったら、ジャンルもそちらに合わせる
  const sec=card.closest('.genre-section');
  if(sec&&sec.dataset.genre!==card.dataset.genre){
    card.dataset.genre=sec.dataset.genre;
    saveGenre(card.dataset.id, sec.dataset.genre, null);
    return;
  }
  updateMoveButtons();
  saveOrder();
});
let dragCard=null, dragStartY=0, dragMoved=false;
cardsBox.addEventListener('pointerdown',e=>{
  const handle=e.target.closest('.drag-handle');
  if(!handle||!document.body.classList.contains('editing')) return;
  dragCard=handle.closest('.card');
  dragStartY=e.clientY;
  dragMoved=false;
  dragCard.classList.add('dragging');
  handle.setPointerCapture(e.pointerId);
  e.preventDefault();
});
cardsBox.addEventListener('pointermove',e=>{
  if(!dragCard) return;
  e.preventDefault();
  const y=e.clientY;
  if(Math.abs(y-dragStartY)>4) dragMoved=true;
  for(const other of cardList()){
    if(other===dragCard) continue;
    const r=other.getBoundingClientRect();
    const mid=r.top+r.height/2;
    const before=dragCard.compareDocumentPosition(other)
      & Node.DOCUMENT_POSITION_PRECEDING;
    if(before&&y<mid){
      other.parentElement.insertBefore(dragCard,other);
      break;
    }
    if(!before&&y>mid){
      other.parentElement.insertBefore(dragCard,other.nextSibling);
      break;
    }
  }
});
function endDrag(){
  if(!dragCard) return;
  const card=dragCard;
  card.classList.remove('dragging');
  dragCard=null;
  const sec=card.closest('.genre-section');
  if(sec&&sec.dataset.genre!==card.dataset.genre){
    card.dataset.genre=sec.dataset.genre;
    saveGenre(card.dataset.id, sec.dataset.genre, null);
    return;
  }
  updateMoveButtons();
  if(dragMoved) saveOrder();
}
cardsBox.addEventListener('pointerup',endDrag);
cardsBox.addEventListener('pointercancel',endDrag);
try{
  if(sessionStorage.getItem('hubEditing')==='1'){
    sessionStorage.removeItem('hubEditing');
    document.body.classList.add('editing');
    toggleBtn.textContent='完了';
  }
}catch(e){}
updateMoveButtons();
</script>"""

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_body(self, body, ctype="text/html; charset=utf-8", code=200, extra=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def host_ip(self):
        # アクセスに使われた自IP（Tailscale内IP等）。リンクと状態確認に使う。
        try:
            return self.connection.getsockname()[0]
        except Exception:
            return "127.0.0.1"

    def app_url(self, app):
        if app.get("url"):
            return app["url"]
        return f"http://{self.host_ip()}:{app['port']}{app.get('path', '/')}"

    def find_app(self, cfg, app_id):
        for app in cfg["apps"]:
            if app["id"] == app_id:
                return app
        return None

    def gate_ok(self, cfg, app):
        if not app.get("gate") or not app.get("pass"):
            return True
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        morsel = cookie.get(f"hub_{app['id']}")
        return bool(morsel) and hmac.compare_digest(
            morsel.value, cookie_value(cfg, app["id"])
        )

    def do_GET(self):
        cfg = load_config()
        path = urlparse(self.path).path
        if path == "/":
            self.index(cfg)
        elif path == "/api/status":
            host = self.host_ip()
            result = {}
            for app in cfg["apps"]:
                code = check_status(host, app["port"]) if app.get("port") else None
                result[app["id"]] = {"up": code is not None, "code": code}
            self.send_body(json.dumps(result), "application/json")
        elif path == "/manifest.json":
            self.send_body(json.dumps(MANIFEST, ensure_ascii=False), "application/json")
        elif path == "/icon.svg":
            self.send_body(ICON_SVG, "image/svg+xml")
        elif path == "/sw.js":
            self.send_body(SW_JS, "application/javascript")
        elif path.startswith("/go/"):
            app = self.find_app(cfg, path[4:])
            if app is None:
                self.send_body(page("見つかりません", "<h1>見つかりません</h1>"), code=404)
            elif self.gate_ok(cfg, app):
                self.send_body("", code=302, extra={"Location": self.app_url(app)})
            else:
                self.pass_form(app)
        else:
            self.send_body(page("見つかりません", "<h1>見つかりません</h1>"), code=404)

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/order":
            self.save_order()
            return
        if path == "/api/genre":
            self.save_genre()
            return
        if path == "/api/genre-rename":
            self.rename_genre()
            return
        if path == "/api/genre-visibility":
            self.save_genre_visibility()
            return
        if path == "/api/app-visibility":
            self.save_app_visibility()
            return
        cfg = load_config()
        if not path.startswith("/go/"):
            self.send_body(page("見つかりません", "<h1>見つかりません</h1>"), code=404)
            return
        app = self.find_app(cfg, path[4:])
        if app is None:
            self.send_body(page("見つかりません", "<h1>見つかりません</h1>"), code=404)
            return
        length = int(self.headers.get("Content-Length", 0))
        form = parse_qs(self.rfile.read(length).decode())
        passphrase = form.get("passphrase", [""])[0]
        if app.get("pass") and verify_passphrase(passphrase, app["pass"]):
            cookie = (
                f"hub_{app['id']}={cookie_value(cfg, app['id'])}; "
                f"Max-Age={COOKIE_MAX_AGE}; Path=/; HttpOnly; SameSite=Lax"
            )
            self.send_body(
                "", code=302,
                extra={"Location": self.app_url(app), "Set-Cookie": cookie},
            )
        else:
            self.pass_form(app, error="合言葉が違います。")

    def save_order(self):
        """一覧の並び順を受け取り、hub_config.json の apps の順序に保存する。"""
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length <= 0 or length > 65536:
                raise ValueError("bad length")
            payload = json.loads(self.rfile.read(length).decode())
            order = payload["order"]
            if not isinstance(order, list) or not all(
                isinstance(x, str) for x in order
            ):
                raise ValueError("bad order")
        except Exception:
            self.send_body(
                json.dumps({"ok": False, "error": "bad request"}),
                "application/json",
                code=400,
            )
            return
        with CONFIG_LOCK:
            cfg = load_config()
            by_id = {app["id"]: app for app in cfg["apps"]}
            # 既存アプリとちょうど同じ集合でなければ受け付けない
            # （欠け・重複・未知のidで一覧が壊れるのを防ぐ）。
            if len(order) != len(by_id) or set(order) != set(by_id):
                self.send_body(
                    json.dumps({"ok": False, "error": "order mismatch"}),
                    "application/json",
                    code=400,
                )
                return
            cfg["apps"] = [by_id[app_id] for app_id in order]
            save_config(cfg)
        self.send_body(json.dumps({"ok": True, "order": order}), "application/json")

    def save_genre(self):
        """アプリのジャンル変更を受け取り、hub_config.json に保存する。

        新しいジャンル名もそのまま受け付ける（画面から自由に追加できる）。
        空文字は既定の割り当てに戻す意味で、genre を消す。
        """
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length <= 0 or length > 65536:
                raise ValueError("bad length")
            payload = json.loads(self.rfile.read(length).decode())
            app_id = payload["id"]
            genre = payload["genre"]
            if not isinstance(app_id, str) or not isinstance(genre, str):
                raise ValueError("bad payload")
            genre = genre.strip()
            if len(genre) > 30:
                raise ValueError("genre too long")
        except Exception:
            self.send_body(
                json.dumps({"ok": False, "error": "bad request"}),
                "application/json",
                code=400,
            )
            return
        with CONFIG_LOCK:
            cfg = load_config()
            app = self.find_app(cfg, app_id)
            if app is None:
                self.send_body(
                    json.dumps({"ok": False, "error": "not found"}),
                    "application/json",
                    code=404,
                )
                return
            if genre:
                app["genre"] = genre
            else:
                app.pop("genre", None)
            save_config(cfg)
            genre = app_genre(app)
        self.send_body(
            json.dumps({"ok": True, "id": app_id, "genre": genre}),
            "application/json",
        )

    def _read_json(self):
        length = int(self.headers.get("Content-Length", 0))
        if length <= 0 or length > 65536:
            raise ValueError("bad length")
        return json.loads(self.rfile.read(length).decode())

    def _bad(self, code=400, error="bad request"):
        self.send_body(json.dumps({"ok": False, "error": error}),
                       "application/json", code=code)

    def rename_genre(self):
        """ジャンル名を変更する。そのジャンルの全アプリに反映される。

        既存の別ジャンル名を指定した場合はそちらへ統合される。
        非表示ジャンルの一覧も合わせて付け替える。
        """
        try:
            payload = self._read_json()
            src, dst = payload["from"], payload["to"]
            if not isinstance(src, str) or not isinstance(dst, str):
                raise ValueError("bad payload")
            src, dst = src.strip(), dst.strip()
            if not src or not dst or len(dst) > 30:
                raise ValueError("bad genre")
        except Exception:
            self._bad()
            return
        with CONFIG_LOCK:
            cfg = load_config()
            targets = [a for a in cfg["apps"] if app_genre(a) == src]
            if not targets:
                self._bad(404, "not found")
                return
            for app in targets:
                app["genre"] = dst
            hidden = cfg.get("hidden_genres") or []
            if src in hidden:
                hidden = [g for g in hidden if g != src]
                if dst not in hidden:
                    hidden.append(dst)
                cfg["hidden_genres"] = hidden
            save_config(cfg)
        self.send_body(json.dumps({"ok": True, "from": src, "to": dst,
                                   "count": len(targets)}), "application/json")

    def save_genre_visibility(self):
        """ジャンルごとの表示/非表示を保存する（hidden_genres）。"""
        try:
            payload = self._read_json()
            genre, hidden = payload["genre"], payload["hidden"]
            if not isinstance(genre, str) or not isinstance(hidden, bool):
                raise ValueError("bad payload")
            genre = genre.strip()
            if not genre:
                raise ValueError("bad genre")
        except Exception:
            self._bad()
            return
        with CONFIG_LOCK:
            cfg = load_config()
            if not any(app_genre(a) == genre for a in cfg["apps"]):
                self._bad(404, "not found")
                return
            hidden_genres = [g for g in (cfg.get("hidden_genres") or [])
                             if g != genre]
            if hidden:
                hidden_genres.append(genre)
            cfg["hidden_genres"] = hidden_genres
            save_config(cfg)
        self.send_body(json.dumps({"ok": True, "genre": genre,
                                   "hidden": hidden}), "application/json")

    def save_app_visibility(self):
        """個別アプリの表示/非表示を保存する（各アプリの hidden）。"""
        try:
            payload = self._read_json()
            app_id, hidden = payload["id"], payload["hidden"]
            if not isinstance(app_id, str) or not isinstance(hidden, bool):
                raise ValueError("bad payload")
        except Exception:
            self._bad()
            return
        with CONFIG_LOCK:
            cfg = load_config()
            app = self.find_app(cfg, app_id)
            if app is None:
                self._bad(404, "not found")
                return
            if hidden:
                app["hidden"] = True
            else:
                app.pop("hidden", None)
            save_config(cfg)
        self.send_body(json.dumps({"ok": True, "id": app_id,
                                   "hidden": hidden}), "application/json")

    def index(self, cfg):
        host = self.host_ip()
        genres = sorted({app_genre(app) for app in cfg["apps"]}, key=genre_sort_key)
        hidden_genres = set(cfg.get("hidden_genres") or [])
        genre_options = "".join(
            f'<option value="{html.escape(g, quote=True)}">{html.escape(g)}</option>'
            for g in genres
        )
        # ジャンルごとにまとめる。各ジャンル内では設定ファイルの並び順を保つ。
        sections = []
        for genre in genres:
            apps = [app for app in cfg["apps"] if app_genre(app) == genre]
            cards = []
            for app in apps:
                code = check_status(host, app["port"]) if app.get("port") else None
                up = code is not None
                dot = "on" if up else "off"
                state = "稼働中" if up else "応答なし"
                lock = (
                    '<div class="lock">合言葉あり</div>'
                    if app.get("gate") and app.get("pass")
                    else ""
                )
                # 設定に公開URL（url）を持つアプリは「公開中」として、
                # URLコピーボタンを自動で付ける。今後追加する公開アプリも同じ。
                copy_row = ""
                if app.get("url"):
                    copy_row = (
                        '<div class="copy-row"><span class="public">公開中</span>'
                        f'<button type="button" class="copy" '
                        f'data-url="{html.escape(app["url"], quote=True)}">URLコピー</button>'
                        '<span class="copied" aria-live="polite"></span></div>'
                    )
                reorder_controls = (
                    '<div class="reorder-controls">'
                    '<span class="drag-handle" title="ドラッグで移動" '
                    'aria-label="ドラッグで移動">\u2261</span>'
                    '<button type="button" class="move move-up" '
                    'aria-label="上へ移動">\u2191</button>'
                    '<button type="button" class="move move-down" '
                    'aria-label="下へ移動">\u2193</button>'
                    '<span class="reorder-label">ドラッグ、または\u2191\u2193で移動</span>'
                    "</div>"
                )
                genre_edit = (
                    '<div class="genre-edit">'
                    "<label>ジャンル</label>"
                    f'<select class="genre-select" data-id="{html.escape(app["id"], quote=True)}">'
                    + genre_options.replace(
                        f'value="{html.escape(genre, quote=True)}"',
                        f'value="{html.escape(genre, quote=True)}" selected',
                        1,
                    )
                    + "</select>"
                    '<input type="text" class="genre-new" maxlength="30" '
                    'placeholder="新しいジャンル">'
                    '<button type="button" class="genre-add">追加して変更</button>'
                    f'<button type="button" class="small app-visibility" '
                    f'data-id="{html.escape(app["id"], quote=True)}" '
                    f'data-hidden="{1 if app.get("hidden") else 0}">'
                    + ("表示に戻す" if app.get("hidden") else "このアプリを非表示")
                    + "</button>"
                    '<span class="genre-msg" aria-live="polite"></span>'
                    "</div>"
                )
                card_cls = "card app-hidden" if app.get("hidden") else "card"
                cards.append(
                    f'<div class="{card_cls}" data-id="{html.escape(app["id"], quote=True)}" '
                    f'data-genre="{html.escape(genre, quote=True)}">'
                    f'<a class="card-link" href="/go/{html.escape(app["id"])}">'
                    f'<span class="dot {dot}" id="dot-{html.escape(app["id"])}"></span>'
                    f'<span><div class="name">{html.escape(app["name"])}</div>'
                    f'<div class="desc">{html.escape(app.get("desc", ""))}</div>'
                    f'<span class="genre-badge">{html.escape(genre)}</span> '
                    '<span class="hidden-badge">非表示中</span></span>'
                    f'<span class="meta"><div class="port">:{app.get("port", "-")}</div>'
                    f'<div class="state" id="state-{html.escape(app["id"])}">{state}</div>'
                    f"{lock}</span></a>{copy_row}{genre_edit}{reorder_controls}</div>"
                )
            genre_hidden = genre in hidden_genres
            sec_cls = "genre-section genre-hidden" if genre_hidden else "genre-section"
            gq = html.escape(genre, quote=True)
            head_edit = (
                '<div class="genre-head-edit">'
                "<label>ジャンル名</label>"
                f'<input type="text" class="genre-rename-input" maxlength="30" '
                f'value="{gq}">'
                f'<button type="button" class="small genre-rename" '
                f'data-genre="{gq}">名前を変更</button>'
                f'<button type="button" class="small genre-visibility" '
                f'data-genre="{gq}" data-hidden="{1 if genre_hidden else 0}">'
                + ("ジャンルを表示に戻す" if genre_hidden else "ジャンルを非表示")
                + "</button>"
                '<span class="genre-msg" aria-live="polite"></span>'
                "</div>"
            )
            sections.append(
                f'<section class="{sec_cls}" data-genre="{gq}">'
                f'<h2 class="genre-title">{html.escape(genre)}'
                f'<span class="count">{len(apps)}件</span>'
                '<span class="hidden-badge">非表示中</span></h2>'
                + head_edit
                + "".join(cards)
                + "</section>"
            )
        chips = (
            '<button type="button" class="chip active" data-filter="">すべて</button>'
            + "".join(
                f'<button type="button" class="chip'
                f'{" chip-hidden" if g in hidden_genres else ""}" '
                f'data-filter="{html.escape(g, quote=True)}">{html.escape(g)}</button>'
                for g in genres
            )
        )
        body = (
            "<h1>アプリ入口</h1>"
            '<p class="sub">タップでアプリへ飛びます。状態は自動で更新されます。'
            "ジャンルは並び替えモードで自由に変更・追加でき、名前変更と表示/非表示も設定できます。</p>"
            f'<div class="genre-filter" id="genreFilter">{chips}</div>'
            '<div class="toolbar">'
            '<button type="button" class="reorder-toggle" id="reorderToggle">'
            "並び替え・ジャンル編集</button>"
            '<span class="reorder-hint">ドラッグ、または\u2191\u2193で移動。'
            "ジャンル名・表示/非表示もここで変更できます</span>"
            '<span class="save-state" id="saveState" aria-live="polite"></span>'
            "</div>"
            '<div id="cards">'
            + "".join(sections)
            + "</div>"
            + INDEX_JS
        )
        self.send_body(page("アプリ入口", body))

    def pass_form(self, app, error=""):
        err = f'<p class="err">{html.escape(error)}</p>' if error else ""
        body = f"""<h1>{html.escape(app['name'])}</h1>
<p class="sub">初回だけ合言葉を入れてください。次からは覚えています。</p>
<form method="post" action="/go/{html.escape(app['id'])}">
{err}
<input type="password" name="passphrase" autocomplete="current-password" autofocus>
<button type="submit">入る</button>
</form>
<p><a class="back" href="/">一覧へ戻る</a></p>"""
        self.send_body(page(app["name"], body), code=401 if error else 200)


def cli(argv):
    cfg = load_config()
    cmd = argv[1]
    if cmd == "list":
        for app in cfg["apps"]:
            gate = "合言葉あり" if app.get("gate") and app.get("pass") else "合言葉なし"
            print(f"{app['id']}\t{app['name']}\t:{app.get('port', '-')}\t{gate}")
        return 0
    if cmd in ("set-pass", "clear-pass") and len(argv) >= 3:
        app = next((a for a in cfg["apps"] if a["id"] == argv[2]), None)
        if app is None:
            print(f"アプリが見つかりません: {argv[2]}", file=sys.stderr)
            return 1
        if cmd == "set-pass":
            passphrase = sys.stdin.readline().rstrip("\n")
            if not passphrase:
                print("合言葉が空です", file=sys.stderr)
                return 1
            app["pass"] = hash_passphrase(passphrase)
            app["gate"] = True
            print(f"{app['id']} に合言葉を設定しました")
        else:
            app.pop("pass", None)
            app["gate"] = False
            print(f"{app['id']} の合言葉を解除しました")
        save_config(cfg)
        return 0
    print(__doc__ or "使い方: server.py [list|set-pass <id>|clear-pass <id>]", file=sys.stderr)
    return 1


if __name__ == "__main__":
    if len(sys.argv) > 1:
        sys.exit(cli(sys.argv))
    load_config()  # 設定ファイルが無ければ既定値で生成
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"app-hub listening on {PORT}", flush=True)
    server.serve_forever()
