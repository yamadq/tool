#!/usr/bin/env python3
"""Music player for a resident Android phone (Termux).

Serves a dark-theme web UI on the tailnet and plays audio on the phone
itself via mpv (AAudio), so output follows the phone's audio route
(speaker / Bluetooth) and seeking is possible over mpv IPC.
Volume via termux-volume.

Env: MUSIC_HOST (default 127.0.0.1), MUSIC_PORT (8808),
     MUSIC_DIR (default ~/storage/shared/Music)
"""
import json
import os
import random
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

HOST = os.environ.get("MUSIC_HOST", "127.0.0.1")
PORT = int(os.environ.get("MUSIC_PORT", "8808"))
MUSIC_DIR = Path(os.environ.get(
    "MUSIC_DIR", str(Path.home() / "storage/shared/Music")))
EXTS = {".mp3", ".m4a", ".flac", ".ogg", ".wav", ".aac"}

lock = threading.Lock()
state = {
    "tracks": [],        # playlist (relative paths) for selected folder
    "all_tracks": [],    # every track under MUSIC_DIR
    "folders": [],       # [{"name": rel dir, "count": n}]
    "folder": "",        # selected folder ("" = all)
    "now": "",           # currently loaded track (relative path)
    "index": -1,         # current track index in playlist
    "playing": False,
    "paused": False,
    "shuffle": False,
    "repeat": "off",     # off | all | one
    "volume": 5,         # 0..15 (music stream)
    "started_at": 0.0,
    "position": 0.0,     # seconds
    "duration": 0.0,     # seconds
}

MPV_SOCK = str(Path.home() / "music-player-mpv.sock")
mpv_proc = None


def _folder_of(rel):
    parts = rel.split("/")
    return "/".join(parts[:-1])


def _apply_folder_locked():
    """Rebuild playlist from all_tracks + selected folder. Lock held."""
    folder = state["folder"]
    if folder:
        state["tracks"] = [t for t in state["all_tracks"]
                           if _folder_of(t) == folder
                           or _folder_of(t).startswith(folder + "/")]
    else:
        state["tracks"] = list(state["all_tracks"])
    # Keep playing track; only remap its position in the new playlist.
    state["index"] = (state["tracks"].index(state["now"])
                      if state["now"] in state["tracks"] else -1)


def scan():
    tracks = []
    if MUSIC_DIR.is_dir():
        for p in sorted(MUSIC_DIR.rglob("*")):
            if p.is_file() and p.suffix.lower() in EXTS:
                tracks.append(str(p.relative_to(MUSIC_DIR)))
    folders = {}
    for t in tracks:
        f = _folder_of(t)
        if f:
            folders[f] = folders.get(f, 0) + 1
    with lock:
        state["all_tracks"] = tracks
        state["folders"] = [{"name": k, "count": folders[k]}
                            for k in sorted(folders)]
        if state["folder"] and state["folder"] not in folders:
            state["folder"] = ""
        _apply_folder_locked()
    return tracks


def run(*args, timeout=20):
    try:
        r = subprocess.run(args, capture_output=True, text=True,
                           timeout=timeout)
        return (r.stdout or "") + (r.stderr or "")
    except Exception as e:  # noqa: BLE001
        return f"error: {e}"


def mpv_cmd(*cmd):
    """Send one IPC command to mpv; return data or None."""
    try:
        with socket.socket(socket.AF_UNIX) as sk:
            sk.settimeout(3)
            sk.connect(MPV_SOCK)
            f = sk.makefile("rw")
            f.write(json.dumps({"command": list(cmd)}) + "\n")
            f.flush()
            for _ in range(20):
                line = f.readline()
                if not line:
                    break
                msg = json.loads(line)
                if "error" in msg:
                    return msg.get("data")
    except Exception:  # noqa: BLE001
        return None
    return None


def mpv_stop():
    global mpv_proc
    mpv_cmd("quit")
    if mpv_proc is not None:
        try:
            mpv_proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            mpv_proc.kill()
        mpv_proc = None


def play_index(i):
    with lock:
        tracks = state["tracks"]
        if not tracks:
            return False
        i %= len(tracks)
        state["index"] = i
        rel = tracks[i]
        state["now"] = rel
        state["playing"] = True
        state["paused"] = False
        state["started_at"] = time.time()
        state["position"] = 0.0
        state["duration"] = 0.0
    path = str(MUSIC_DIR / rel)
    global mpv_proc
    mpv_stop()
    try:
        os.unlink(MPV_SOCK)
    except OSError:
        pass
    mpv_proc = subprocess.Popen(
        ["mpv", "--no-video", "--ao=aaudio", "--really-quiet",
         f"--input-ipc-server={MPV_SOCK}", path],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True


def next_index(step=1):
    with lock:
        n = len(state["tracks"])
        if n == 0:
            return -1
        if state["shuffle"] and step > 0 and n > 1:
            cur = state["index"]
            choices = [i for i in range(n) if i != cur]
            return random.choice(choices)
        return (state["index"] + step) % n


def watcher():
    """Poll mpv position; detect track end and advance."""
    while True:
        time.sleep(1)
        with lock:
            playing, paused = state["playing"], state["paused"]
            started = state["started_at"]
            repeat = state["repeat"]
            idx = state["index"]
            n = len(state["tracks"])
        if not playing:
            continue
        pos = mpv_cmd("get_property", "time-pos")
        dur = mpv_cmd("get_property", "duration")
        if pos is not None:
            with lock:
                state["position"] = float(pos)
                if dur:
                    state["duration"] = float(dur)
            continue
        # mpv gone: track ended (or failed). Ignore startup grace.
        if paused or time.time() - started < 8:
            continue
        if mpv_proc is not None and mpv_proc.poll() is None:
            continue
        if repeat == "one":
            play_index(idx)
        elif repeat == "all" or idx < n - 1 or state["shuffle"]:
            play_index(next_index(1) if idx >= 0 else 0)
        else:
            with lock:
                state["playing"] = False
                state["position"] = 0.0


PAGE = """<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>音楽プレイヤー</title>
<style>
body{background:#0f1115;color:#e6e8ec;font-family:sans-serif;margin:0;padding:16px}
h1{font-size:20px;margin:0 0 4px}
.sub{color:#9aa3ad;font-size:13px;margin-bottom:14px}
.now{background:#1a1e26;border-radius:12px;padding:14px;margin-bottom:14px}
.now .t{font-size:16px;font-weight:600;word-break:break-all}
.now .s{color:#9aa3ad;font-size:13px;margin-top:4px}
.controls{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px}
button{background:#232936;color:#e6e8ec;border:1px solid #333b4d;border-radius:10px;
 padding:12px 16px;font-size:15px;cursor:pointer}
button:active{background:#2e3648}
button.on{background:#2b4a7a;border-color:#3d6bb0}
.vol{display:flex;align-items:center;gap:10px;margin-bottom:16px}
input[type=range]{flex:1}
.track{padding:11px 12px;border-bottom:1px solid #222836;cursor:pointer;
 word-break:break-all;font-size:14px}
.track:hover{background:#171b23}
.track.cur{background:#1d2a40;color:#fff}
.dir{color:#7f8896;font-size:12px}
.folders{display:flex;gap:8px;overflow-x:auto;padding-bottom:6px;margin-bottom:12px}
.folders button{white-space:nowrap;padding:9px 14px;font-size:14px}
</style></head><body>
<h1>音楽プレイヤー</h1>
<div class="sub" id="count"></div>
<div class="folders" id="folders"></div>
<div class="now"><div class="t" id="now">停止中</div>
<div class="s" id="status"></div></div>
<div class="controls">
<button onclick="act('prev')">⏮ 前</button>
<button onclick="act('toggle')" id="toggle">▶ 再生</button>
<button onclick="act('stop')">⏹ 停止</button>
<button onclick="act('next')">次 ⏭</button>
<button onclick="act('shuffle')" id="shuffle">シャッフル</button>
<button onclick="act('repeat')" id="repeat">リピート: 切</button>
<button onclick="act('rescan')">再読込</button>
</div>
<div class="vol"><span id="pos">0:00</span>
<input type="range" min="0" max="100" step="0.1" value="0" id="seek"
 oninput="seeking=true;showPos(this.value)"
 onchange="doSeek(this.value)">
<span id="dur">0:00</span></div>
<div class="vol"><span>音量</span>
<input type="range" min="0" max="15" id="vol" onchange="setVol(this.value)">
<span id="voln"></span></div>
<div id="list"></div>
<script>
async function refresh(){
 const r=await fetch('/api/state'); const s=await r.json();
 document.getElementById('count').textContent=
   (s.folder?s.folder+' / ':'すべて / ')+s.tracks.length+'曲';
 const fb=document.getElementById('folders'); fb.innerHTML='';
 const mk=(label,val)=>{
   const b=document.createElement('button');
   b.textContent=label;
   b.className=(s.folder===val)?'on':'';
   b.onclick=()=>act('folder?f='+encodeURIComponent(val));
   fb.appendChild(b);
 };
 mk('すべて ('+s.all_tracks.length+')','');
 s.folders.forEach(f=>mk(f.name+' ('+f.count+')',f.name));
 document.getElementById('now').textContent=
   s.now?s.now.split('/').pop():'停止中';
 document.getElementById('status').textContent=
   s.playing?(s.paused?'一時停止中':'再生中'):'停止中';
 document.getElementById('toggle').textContent=
   (s.playing&&!s.paused)?'⏸ 一時停止':'▶ 再生';
 document.getElementById('shuffle').className=s.shuffle?'on':'';
 const rep={off:'切',all:'全曲',one:'1曲'};
 document.getElementById('repeat').textContent='リピート: '+rep[s.repeat];
 document.getElementById('repeat').className=s.repeat!=='off'?'on':'';
 const sk=document.getElementById('seek');
 sk.max=s.duration||0;
 if(!seeking){sk.value=s.position||0;
   document.getElementById('pos').textContent=fmt(s.position);}
 document.getElementById('dur').textContent=fmt(s.duration);
 document.getElementById('vol').value=s.volume;
 document.getElementById('voln').textContent=s.volume;
 const list=document.getElementById('list'); list.innerHTML='';
 s.tracks.forEach((t,i)=>{
   const d=document.createElement('div');
   d.className='track'+(t===s.now?' cur':'');
   const parts=t.split('/');
   d.innerHTML='';
   const name=document.createElement('span');
   name.textContent=((t===s.now&&s.playing)?'▶ ':'')+parts.pop();
   d.appendChild(name);
   if(parts.length){const dir=document.createElement('div');
     dir.className='dir';dir.textContent=parts.join('/');d.appendChild(dir);}
   d.onclick=()=>act('play?i='+i);
   list.appendChild(d);
 });
}
let seeking=false;
function fmt(x){x=Math.max(0,Math.floor(x||0));
 return Math.floor(x/60)+':'+String(x%60).padStart(2,'0');}
function showPos(v){document.getElementById('pos').textContent=fmt(v);}
async function doSeek(v){await fetch('/api/seek?t='+v);seeking=false;refresh();}
async function act(a){await fetch('/api/'+a);refresh();}
async function setVol(v){await fetch('/api/volume?v='+v);refresh();}
refresh(); setInterval(refresh,2000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_json(self, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/":
            body = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if u.path == "/health":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
            return
        if u.path == "/api/state":
            with lock:
                self.send_json(dict(state))
            return
        if u.path == "/api/play":
            i = int(q.get("i", ["0"])[0])
            play_index(i)
        elif u.path == "/api/toggle":
            with lock:
                playing, paused, idx = (state["playing"], state["paused"],
                                        state["index"])
            if playing and not paused:
                mpv_cmd("set_property", "pause", True)
                with lock:
                    state["paused"] = True
            elif playing and paused:
                mpv_cmd("set_property", "pause", False)
                with lock:
                    state["paused"] = False
                    state["started_at"] = time.time()
            else:
                play_index(idx if idx >= 0 else 0)
        elif u.path == "/api/stop":
            mpv_stop()
            with lock:
                state["playing"] = False
                state["paused"] = False
                state["position"] = 0.0
        elif u.path == "/api/next":
            play_index(next_index(1))
        elif u.path == "/api/prev":
            play_index(next_index(-1))
        elif u.path == "/api/shuffle":
            with lock:
                state["shuffle"] = not state["shuffle"]
        elif u.path == "/api/repeat":
            with lock:
                order = ["off", "all", "one"]
                state["repeat"] = order[(order.index(state["repeat"]) + 1) % 3]
        elif u.path == "/api/seek":
            t = max(0.0, float(q.get("t", ["0"])[0]))
            mpv_cmd("seek", t, "absolute")
            with lock:
                state["position"] = t
        elif u.path == "/api/volume":
            v = max(0, min(15, int(q.get("v", ["5"])[0])))
            run("termux-volume", "music", str(v))
            with lock:
                state["volume"] = v
        elif u.path == "/api/rescan":
            scan()
        elif u.path == "/api/folder":
            f = q.get("f", [""])[0]
            with lock:
                names = [x["name"] for x in state["folders"]]
                state["folder"] = f if f in names else ""
                _apply_folder_locked()
        else:
            self.send_response(404)
            self.end_headers()
            return
        with lock:
            self.send_json(dict(state))


if __name__ == "__main__":
    scan()
    threading.Thread(target=watcher, daemon=True).start()
    print(f"music-player on {HOST}:{PORT}, {len(state['tracks'])} tracks",
          flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
