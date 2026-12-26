#!/usr/bin/env python3
"""稼働状況: 常駐端末で今何が動いているかを確認する画面。

Python標準ライブラリのみ、単一ファイル。外部CDNは使わない。
tmuxセッション、ポート応答、自動起動スクリプト、Funnel公開状態と、
端末の温度・電池・メモリ・ストレージ・稼働時間・負荷を表示する。

環境変数:
  STATUS_HOST       待ち受けアドレス（既定 127.0.0.1）
  STATUS_PORT       ポート（既定 8805）
  STATUS_START_ALL  自動起動スクリプト（既定 ~/start-all.sh）
  STATUS_TAILSCALE_BIN   tailscale CLI（既定 ~/tailscale-cli/tailscale）
  STATUS_TAILSCALE_SOCK  tailscaled ソケット（既定 ~/tailscale-cli/tailscaled.sock）
"""
import json
import os
import re
import shutil
import socket
import subprocess
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HOST = os.environ.get("STATUS_HOST", "127.0.0.1")
PORT = int(os.environ.get("STATUS_PORT", "8805"))
START_ALL = os.path.expanduser(os.environ.get("STATUS_START_ALL", "~/start-all.sh"))
TS_BIN = os.path.expanduser(
    os.environ.get("STATUS_TAILSCALE_BIN", "~/tailscale-cli/tailscale")
)
TS_SOCK = os.path.expanduser(
    os.environ.get("STATUS_TAILSCALE_SOCK", "~/tailscale-cli/tailscaled.sock")
)

# tmuxセッション名 -> 表示名・説明・ポート（ポートなしは None）
KNOWN = {
    "desk1": ("Overnight Desk 1台目", "ペーパー運用（一日中運転）", None),
    "desk2": ("Overnight Desk 2台目", "ペーパー運用（一日中運転）", None),
    "desk3": ("Overnight Desk 3台目", "ペーパー運用（一日中運転）", None),
    "desk4": ("Overnight Desk 4台目", "ペーパー運用（一日中運転）", None),
    "desk5": ("Overnight Desk 5台目", "ペーパー運用（一日中運転）", None),
    "balwatch": ("残高通知", "残高が動いたら通知", None),
    "watch": ("温度見張り", "高温時の警告・自動停止", None),
    "tsfunnel": ("公開用Tailscale", "Funnel公開の土台", None),
    "webdav": ("WebDAV", "共有ストレージのファイル共有", 8080),
    "saihaza": ("リアル災ハザ", "マルチ版ゲームサーバー", 8780),
    "teamtasks": ("チームタスク", "チーム共有のタスク管理", 8790),
    "apphub": ("アプリ入口（ハブ）", "アプリ一覧ページ", 8800),
    "filebox": ("ファイル置き場", "ブラウザでアップロード・ダウンロード", 8801),
    "shopmemo": ("shopmemo", "家族の買い物メモ", 8802),
    "battery": ("温度・電池", "温度記録と残量表示", 8803),
    "deskperf": ("Overnight Desk 成績", "残高・損益・レポート表示", 8804),
    "statusboard": ("稼働状況", "この画面", PORT),
}
# tmux外のサービス（名前, 説明, ポート, HTTP確認するか）
EXTRA = [
    ("SSH", "遠隔ログイン", 8022, False),
    ("RemoteTail", "画面操作", 5555, False),
]


DESK_VARIANTS = os.path.expanduser(
    os.environ.get("STATUS_DESK_VARIANTS",
                   "~/overnight-desk/instances/variants.json")
)


def desk_variant_desc(session):
    """Overnight Desk各台の条件分け（variants.json）から説明文を作る。"""
    try:
        with open(DESK_VARIANTS, encoding="utf-8") as f:
            v = (json.load(f).get("variants") or {}).get(session)
    except Exception:
        v = None
    if not v:
        return None
    s = v.get("settings") or {}
    parts = []
    if s.get("scanner_max_h1_change_pct") is not None:
        parts.append(f"h1上限+{s['scanner_max_h1_change_pct']:g}%")
    if s.get("executor_dip_pct") is not None:
        parts.append(f"押し目{s['executor_dip_pct']:g}%")
    label = v.get("label") or ""
    return "ペーパー運用・" + label + ("（" + " / ".join(parts) + "）" if parts else "")


def run(cmd, timeout=5):
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return out.stdout
    except Exception:
        return ""


def tmux_sessions():
    """{セッション名: 開始epoch} を返す。tmuxがなければ空。"""
    exe = shutil.which("tmux")
    if not exe:
        return {}
    out = run([exe, "ls", "-F", "#{session_name}\t#{session_created}"])
    sessions = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 2 and parts[0]:
            try:
                sessions[parts[0]] = int(parts[1])
            except ValueError:
                sessions[parts[0]] = None
    return sessions


def autostart_sessions():
    """自動起動スクリプトに入っているtmuxセッション名の集合。

    起動コマンドの中身（認証情報等）は読まず、セッション名だけを拾う。
    """
    names = set()
    try:
        with open(START_ALL, encoding="utf-8", errors="ignore") as f:
            for line in f:
                for m in re.finditer(r"new-session\s+-d\s+-s\s+([A-Za-z0-9_-]+)", line):
                    names.add(m.group(1))
    except OSError:
        pass
    return names


def funnel_public_ports():
    """Funnelで公開中の {ポート: パス} を返す。取れなければ空。"""
    if not (os.path.exists(TS_BIN) and os.path.exists(TS_SOCK)):
        return {}
    out = run([TS_BIN, f"--socket={TS_SOCK}", "funnel", "status"], timeout=8)
    public = {}
    for line in out.splitlines():
        m = re.search(r"\|--\s+(\S+)\s+proxy\s+https?://[^:/]+:(\d+)", line)
        if m:
            public[int(m.group(2))] = m.group(1)
    return public


def port_open(port):
    hosts = ["127.0.0.1"]
    if HOST not in hosts and HOST != "0.0.0.0":
        hosts.append(HOST)
    for host in hosts:
        s = socket.socket()
        s.settimeout(1.0)
        try:
            s.connect((host, port))
            return host
        except OSError:
            pass
        finally:
            s.close()
    return None


def http_status(host, port):
    try:
        with socket.create_connection((host, port), timeout=2) as s:
            s.sendall(b"GET / HTTP/1.0\r\nHost: localhost\r\n\r\n")
            data = s.recv(200).decode("iso-8859-1", "ignore")
        m = re.match(r"HTTP/\d\.\d\s+(\d+)", data)
        return int(m.group(1)) if m else None
    except OSError:
        return None


def check_port(port, http=True):
    host = port_open(port)
    if host is None:
        return {"open": False, "http": None}
    return {"open": True, "http": http_status(host, port) if http else None}


def services():
    sessions = tmux_sessions()
    autostart = autostart_sessions()
    public = funnel_public_ports()
    items = []
    names = list(KNOWN) + [n for n in sessions if n not in KNOWN]
    for name in names:
        label, desc, port = KNOWN.get(name, (name, "", None))
        variant_desc = desk_variant_desc(name)
        if variant_desc:
            desc = variant_desc
        items.append(
            {
                "id": name,
                "name": label,
                "desc": desc,
                "port": port,
                "session": name in sessions,
                "started": sessions.get(name),
                "autostart": name in autostart,
                "public_path": public.get(port) if port else None,
                "http": True,
            }
        )
    for label, desc, port, http in EXTRA:
        items.append(
            {
                "id": label.lower(),
                "name": label,
                "desc": desc,
                "port": port,
                "session": None,
                "started": None,
                "autostart": None,
                "public_path": public.get(port),
                "http": http,
            }
        )

    def fill(item):
        if item["port"]:
            r = check_port(item["port"], http=item["http"])
            item["port_open"] = r["open"]
            item["http_status"] = r["http"]
        else:
            item["port_open"] = None
            item["http_status"] = None
        # 稼働判定: ポートがあればポート応答、なければセッション有無
        if item["port"]:
            item["running"] = bool(item["port_open"])
        else:
            item["running"] = bool(item["session"])

    threads = [threading.Thread(target=fill, args=(i,)) for i in items]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for i in items:
        i.pop("http", None)
    return items


def battery():
    exe = shutil.which("termux-battery-status")
    if not exe:
        return None
    try:
        d = json.loads(run([exe], timeout=10))
        return {
            "temperature": d.get("temperature"),
            "percentage": d.get("percentage"),
            "status": d.get("status"),
            "plugged": d.get("plugged"),
            "health": d.get("health"),
        }
    except Exception:
        return None


def memory():
    info = {}
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                k, _, v = line.partition(":")
                info[k.strip()] = int(v.split()[0]) * 1024  # kB -> bytes
    except Exception:
        return None
    total = info.get("MemTotal")
    avail = info.get("MemAvailable")
    if not total:
        return None
    return {"total": total, "available": avail, "used": total - (avail or 0)}


def storage():
    for path in ("~/storage/shared", "~"):
        p = os.path.expanduser(path)
        if os.path.isdir(p):
            try:
                u = shutil.disk_usage(p)
                return {"total": u.total, "used": u.used, "free": u.free}
            except OSError:
                continue
    return None


def uptime_seconds():
    try:
        with open("/proc/uptime", encoding="utf-8") as f:
            return float(f.read().split()[0])
    except Exception:
        pass
    # Androidでは /proc/uptime が読めないため uptime コマンドを解析する
    out = run(["uptime"])
    m = re.search(r"up\s+(?:(\d+)\s+days?,\s*)?(?:(\d+):(\d+)|(\d+)\s+min)", out)
    if not m:
        return None
    days = int(m.group(1) or 0)
    if m.group(4):
        return days * 86400 + int(m.group(4)) * 60
    return days * 86400 + int(m.group(2)) * 3600 + int(m.group(3)) * 60


def load_average():
    try:
        with open("/proc/loadavg", encoding="utf-8") as f:
            return [float(x) for x in f.read().split()[:3]]
    except Exception:
        pass
    try:
        return list(os.getloadavg())
    except Exception:
        pass
    out = run(["uptime"])
    m = re.search(r"load average:\s*([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)", out)
    if m:
        return [float(m.group(i)) for i in (1, 2, 3)]
    return None


def status_data():
    load = load_average()
    return {
        "at": datetime.now().isoformat(timespec="seconds"),
        "services": services(),
        "battery": battery(),
        "memory": memory(),
        "storage": storage(),
        "uptime": uptime_seconds(),
        "load": load,
    }


PAGE = """<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>稼働状況</title>
<style>
  :root { color-scheme: light dark; }
  body { font-family: system-ui, sans-serif; margin: 0 auto; padding: 16px;
         max-width: 960px; background: Canvas; color: CanvasText; }
  h1 { font-size: 20px; margin: 0 0 4px; }
  .sub { opacity: .65; font-size: 13px; margin-bottom: 16px; }
  .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
           gap: 10px; margin-bottom: 20px; }
  .card { border: 1px solid color-mix(in srgb, CanvasText 18%, transparent);
          border-radius: 12px; padding: 12px; }
  .card .label { font-size: 12px; opacity: .65; }
  .card .value { font-size: 24px; font-weight: 700; margin-top: 2px; }
  .card .note { font-size: 12px; opacity: .65; margin-top: 2px; }
  .hot { color: #d97706; } .danger { color: #dc2626; }
  h2 { font-size: 16px; margin: 0 0 10px; }
  /* 一覧の並び: タスク（名前）→ 説明 → ポート番号 → 状態など */
  .svc-head, .svc { display: grid; gap: 4px 14px; align-items: center;
         grid-template-columns: minmax(170px, 240px) 1fr 130px auto;
         padding: 10px 12px; }
  .svc-head { font-size: 12px; opacity: .65; padding-top: 0; padding-bottom: 6px; }
  .svc { border: 1px solid color-mix(in srgb, CanvasText 18%, transparent);
         border-radius: 12px; margin-bottom: 8px; }
  .dot { width: 10px; height: 10px; border-radius: 50%; flex: none; }
  .on { background: #22c55e; } .off { background: #dc2626; }
  .c-name { display: flex; align-items: center; gap: 8px; min-width: 0;
            font-weight: 600; }
  .c-desc { font-size: 13px; opacity: .75; min-width: 0; }
  .c-port { font-size: 13px; font-variant-numeric: tabular-nums;
            white-space: nowrap; }
  .c-port .http { display: block; font-size: 11px; opacity: .65; }
  .c-port .none { opacity: .45; }
  .badges { display: flex; gap: 6px; flex-wrap: wrap; justify-content: flex-end; }
  .badge { font-size: 11px; padding: 2px 8px; border-radius: 999px;
           border: 1px solid color-mix(in srgb, CanvasText 25%, transparent);
           white-space: nowrap; }
  .badge.pub { background: #2563eb; color: #fff; border-color: transparent; }
  .badge.stop { background: #dc2626; color: #fff; border-color: transparent; }
  .badge.run { border-color: #22c55e; color: #16a34a; }
  @media (max-width: 719px) {
    .svc-head { display: none; }
    .svc { grid-template-columns: 1fr; }
    .c-port .http { display: inline; margin-left: 6px; }
    .badges { justify-content: flex-start; }
  }
</style>
</head>
<body>
<h1>稼働状況</h1>
<div class="sub" id="at">読み込み中…</div>
<div class="cards" id="cards"></div>
<h2>サービス</h2>
<div class="svc-head"><div>タスク</div><div>説明</div><div>ポート番号</div><div>状態など</div></div>
<div id="services"></div>
<script>
const fmtBytes = b => b == null ? "--" :
  b >= 1e9 ? (b/1e9).toFixed(1) + " GB" : (b/1e6).toFixed(0) + " MB";
const fmtUptime = s => {
  if (s == null) return "--";
  const d = Math.floor(s/86400), h = Math.floor(s%86400/3600), m = Math.floor(s%3600/60);
  return (d ? d + "日 " : "") + h + "時間 " + m + "分";
};
const esc = s => String(s ?? "").replace(/[&<>"]/g,
  c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));

async function refresh() {
  let d;
  try { d = await (await fetch("/api/status")).json(); }
  catch (e) { document.getElementById("at").textContent = "取得に失敗しました"; return; }
  document.getElementById("at").textContent = "更新 " + d.at.replace("T", " ");
  const b = d.battery || {}, mem = d.memory || {}, st = d.storage || {};
  const tempCls = b.temperature >= 45 ? "danger" : b.temperature >= 40 ? "hot" : "";
  const cards = [
    ["温度", b.temperature != null ? b.temperature.toFixed(1) + "℃" : "--",
     b.health || "", tempCls],
    ["電池", b.percentage != null ? b.percentage + "%" : "--",
     [b.status, b.plugged].filter(Boolean).join(" / "), ""],
    ["メモリ", mem.total ? Math.round(mem.used/mem.total*100) + "%" : "--",
     fmtBytes(mem.used) + " / " + fmtBytes(mem.total), ""],
    ["ストレージ", st.total ? Math.round(st.used/st.total*100) + "%" : "--",
     fmtBytes(st.used) + " / " + fmtBytes(st.total) + "（空き " + fmtBytes(st.free) + "）", ""],
    ["稼働時間", fmtUptime(d.uptime), "", ""],
    ["負荷", d.load ? d.load[0].toFixed(2) : "--",
     d.load ? d.load.map(x => x.toFixed(2)).join(" / ") : "", ""],
  ];
  document.getElementById("cards").innerHTML = cards.map(c =>
    `<div class="card"><div class="label">${c[0]}</div>` +
    `<div class="value ${c[3]}">${esc(c[1])}</div>` +
    `<div class="note">${esc(c[2])}</div></div>`).join("");
  document.getElementById("services").innerHTML = d.services.map(s => {
    // 並び: タスク（名前）→ 説明 → ポート番号 → 状態など
    const badges = [];
    badges.push(s.running ? '<span class="badge run">稼働中</span>'
                          : '<span class="badge stop">停止中</span>');
    if (s.public_path) badges.push(
      `<span class="badge pub">公開中 ${esc(s.public_path)}</span>`);
    if (s.autostart === true) badges.push('<span class="badge">自動起動</span>');
    if (s.autostart === false) badges.push('<span class="badge">自動起動なし</span>');
    if (s.started) badges.push('<span class="badge">開始 ' +
      esc(new Date(s.started*1000).toLocaleString("ja-JP",
        {month:"numeric", day:"numeric", hour:"2-digit", minute:"2-digit"})) + "</span>");
    const port = s.port
      ? `ポート ${s.port}` + (s.http_status
          ? `<span class="http">HTTP ${s.http_status}</span>` : "")
      : '<span class="none">ポートなし</span>';
    return `<div class="svc">` +
      `<div class="c-name"><span class="dot ${s.running ? "on" : "off"}"></span>` +
      `<span>${esc(s.name)}</span></div>` +
      `<div class="c-desc">${esc(s.desc)}</div>` +
      `<div class="c-port">${port}</div>` +
      `<div class="badges">${badges.join("")}</div></div>`;
  }).join("");
}
refresh();
setInterval(refresh, 5000);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_body(self, body, content_type, status=200):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            self.send_body(PAGE, "text/html; charset=utf-8")
        elif path == "/api/status":
            self.send_body(
                json.dumps(status_data(), ensure_ascii=False),
                "application/json; charset=utf-8",
            )
        elif path == "/healthz":
            self.send_body("ok", "text/plain; charset=utf-8")
        else:
            self.send_body("not found", "text/plain; charset=utf-8", 404)


if __name__ == "__main__":
    print(f"status-board listening on {HOST}:{PORT}", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
