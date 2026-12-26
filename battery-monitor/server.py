#!/usr/bin/env python3
"""温度・電池: 常駐端末のバッテリー温度と残量の見張り画面。

Python標準ライブラリのみ、単一ファイル。外部CDNは使わない。
温度を5分ごとにCSVへ記録し、現在値と推移を表示する（旧温度グラフの記録機能を統合）。

環境変数:
  BATTERY_HOST  待ち受けアドレス（既定 127.0.0.1）
  BATTERY_PORT  ポート（既定 8803）
  BATTERY_CSV   温度履歴CSV（既定 このファイルと同じフォルダの battery_history.csv）
  BATTERY_RECORD_INTERVAL  記録間隔秒（既定 300）
"""
import csv
import json
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HOST = os.environ.get("BATTERY_HOST", "127.0.0.1")
PORT = int(os.environ.get("BATTERY_PORT", "8803"))
BATTERY_CSV = os.path.expanduser(
    os.environ.get(
        "BATTERY_CSV",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "battery_history.csv"),
    )
)
RECORD_INTERVAL = int(os.environ.get("BATTERY_RECORD_INTERVAL", "300"))


def num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def read_battery_current():
    """termux-battery-status があれば現在値、なければCSVの最終行。"""
    exe = shutil.which("termux-battery-status")
    if exe:
        try:
            out = subprocess.run([exe], capture_output=True, text=True, timeout=10)
            d = json.loads(out.stdout)
            return {
                "temperature": num(d.get("temperature")),
                "percentage": num(d.get("percentage")),
                "status": d.get("status"),
                "health": d.get("health"),
                "plugged": d.get("plugged"),
                "source": "現在値",
                "at": datetime.now().isoformat(timespec="seconds"),
            }
        except Exception:
            pass
    rows = load_battery_history(hours=48)
    if rows:
        r = rows[-1]
        return {
            "temperature": r["temperature"],
            "percentage": r["percentage"],
            "status": r.get("status"),
            "health": None,
            "plugged": r.get("plugged"),
            "source": "記録の最終値",
            "at": r["time"],
        }
    return None


def load_battery_history(hours=24):
    if not os.path.exists(BATTERY_CSV):
        return []
    cutoff = datetime.now() - timedelta(hours=hours)
    rows = []
    try:
        with open(BATTERY_CSV, encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                try:
                    t = datetime.fromisoformat(r["time"])
                except Exception:
                    continue
                temp = num(r.get("temperature"))
                if temp is None or t < cutoff:
                    continue
                rows.append(
                    {
                        "time": r["time"],
                        "temperature": temp,
                        "percentage": num(r.get("percentage")),
                        "status": r.get("status"),
                        "plugged": r.get("plugged"),
                    }
                )
    except OSError:
        return []
    return rows


def record_once():
    """現在値をCSVへ1行追記する（旧 aquos_status.py の記録機能）。"""
    exe = shutil.which("termux-battery-status")
    if not exe:
        return False
    try:
        out = subprocess.run([exe], capture_output=True, text=True, timeout=20)
        d = json.loads(out.stdout)
    except Exception:
        return False
    if d.get("temperature") is None:
        return False
    new = not os.path.exists(BATTERY_CSV)
    try:
        with open(BATTERY_CSV, "a", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["time", "temperature", "percentage", "status", "plugged"])
            w.writerow([
                datetime.now().isoformat(timespec="seconds"),
                d.get("temperature"), d.get("percentage"),
                d.get("status"), d.get("plugged"),
            ])
    except OSError:
        return False
    return True


def record_loop():
    while True:
        record_once()
        time.sleep(RECORD_INTERVAL)


def battery_data():
    history = load_battery_history(24)
    current = read_battery_current()
    temps = [r["temperature"] for r in history]
    stats = None
    if temps:
        stats = {
            "min": min(temps),
            "max": max(temps),
            "avg": sum(temps) / len(temps),
            "count": len(temps),
            "from": history[0]["time"],
            "to": history[-1]["time"],
        }
    history48 = load_battery_history(48)
    temps48 = [r["temperature"] for r in history48]
    stats48 = None
    if temps48:
        stats48 = {"min": min(temps48), "max": max(temps48),
                   "avg": sum(temps48) / len(temps48), "count": len(temps48)}
    return {"current": current, "history": history, "stats": stats,
            "history48": history48, "stats48": stats48}


CSS = """
*{box-sizing:border-box}
body{margin:0;font-family:-apple-system,'Hiragino Sans','Noto Sans JP',sans-serif;
background:#111418;color:#e8ecf1;padding:18px 14px 44px}
.wrap{max-width:760px;margin:0 auto}
h1{font-size:22px;margin:4px 0 6px}
.sub{color:#9aa7b4;font-size:13px;margin:0 0 16px;line-height:1.6}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:12px}
.card{background:#1c2530;border:1px solid #2b3644;border-radius:15px;padding:16px;margin-bottom:12px}
.grid .card{margin-bottom:0}
.label{color:#9aa7b4;font-size:13px}
.big{font-size:46px;font-weight:750;line-height:1.15;margin:4px 0}
.unit{font-size:20px;color:#9aa7b4;font-weight:600}
.note{color:#9aa7b4;font-size:13px;line-height:1.7}
.badge{display:inline-block;padding:3px 10px;border-radius:999px;font-size:12px;font-weight:700;
background:#23405f;color:#bcd9ff}
.badge.ok{background:#123c2a;color:#7ce8b1}.badge.warn{background:#4a3510;color:#ffc46b}
.badge.danger{background:#4d1717;color:#ff9a9a}.badge.red{background:#4d1717;color:#ff9a9a}
.badge.green{background:#123c2a;color:#7ce8b1}.badge.quiet{background:#333d49;color:#c6d2de}
.bar{height:14px;border-radius:999px;background:#2b3644;overflow:hidden;margin:10px 0 6px}
.bar i{display:block;height:100%;background:#3ddc97;border-radius:999px;transition:width .4s}
canvas{width:100%;height:240px;display:block}
canvas.small{height:170px}
table{width:100%;border-collapse:collapse;font-size:14px}
th,td{text-align:left;padding:9px 6px;border-bottom:1px solid #2b3644;vertical-align:top}
th{color:#9aa7b4;font-size:12px;font-weight:600}
td.r,th.r{text-align:right}
.pos{color:#3ddc97}.neg{color:#ff6b81}.muted{color:#9aa7b4}
.empty{color:#9aa7b4;padding:10px 2px;line-height:1.7}
.kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-bottom:12px}
.kpi{background:#1c2530;border:1px solid #2b3644;border-radius:14px;padding:13px 10px;text-align:center}
.kpi .v{font-size:21px;font-weight:750;margin-top:3px;word-break:break-all}
.kpi .l{color:#9aa7b4;font-size:12px}
@media(max-width:560px){.big{font-size:38px}.kpis{grid-template-columns:1fr 1fr}}
"""

COMMON_JS = """
const $=id=>document.getElementById(id);
const fmt=(v,d=2)=>v==null||isNaN(v)?'--':Number(v).toLocaleString('ja-JP',{minimumFractionDigits:d,maximumFractionDigits:d});
const signed=(v,d=2)=>v==null||isNaN(v)?'--':(v>0?'+':'')+fmt(v,d);
const cls=v=>v>0?'pos':v<0?'neg':'muted';
function esc(s){const d=document.createElement('div');d.textContent=s==null?'':String(s);return d.innerHTML;}
function setupCanvas(c){
  const r=c.getBoundingClientRect(),dpr=window.devicePixelRatio||1;
  c.width=Math.max(300,Math.round(r.width*dpr));c.height=Math.round(r.height*dpr);
  const x=c.getContext('2d');x.scale(dpr,dpr);return[x,r.width,r.height];
}
function lineChart(id,points,opts={}){
  const c=$(id),[x,W,H]=setupCanvas(c);x.clearRect(0,0,W,H);
  x.font='11px sans-serif';
  if(!points.length){x.fillStyle='#9aa7b4';x.fillText('記録がまだありません',12,28);return;}
  const vals=points.map(p=>p.value);
  let lo=opts.lo!=null?opts.lo:Math.min(...vals),hi=opts.hi!=null?opts.hi:Math.max(...vals);
  if(hi-lo< (opts.minSpan||1)){const m=(hi+lo)/2,s=(opts.minSpan||1)/2;lo=m-s;hi=m+s;}
  const padL=44,padR=10,padT=14,padB=26,pw=W-padL-padR,ph=H-padT-padB;
  const X=i=>padL+(points.length===1?pw/2:i/(points.length-1)*pw);
  const Y=v=>padT+(hi-v)/(hi-lo)*ph;
  x.strokeStyle='#2b3644';x.fillStyle='#9aa7b4';x.lineWidth=1;
  for(let i=0;i<=4;i++){const v=lo+(hi-lo)*i/4,y=Y(v);
    x.beginPath();x.moveTo(padL,y);x.lineTo(W-padR,y);x.stroke();
    x.fillText(fmt(v,opts.decimals??0),4,y+4);}
  (opts.lines||[]).forEach(([v,col,label])=>{if(v<lo||v>hi)return;const y=Y(v);
    x.strokeStyle=col;x.setLineDash([6,4]);x.beginPath();x.moveTo(padL,y);x.lineTo(W-padR,y);x.stroke();
    x.setLineDash([]);x.fillStyle=col;x.fillText(label,W-padR-42,y-5);});
  x.strokeStyle=opts.color||'#4da3ff';x.lineWidth=2.4;x.lineJoin='round';x.beginPath();
  points.forEach((p,i)=>i?x.lineTo(X(i),Y(p.value)):x.moveTo(X(i),Y(p.value)));x.stroke();
  if(points.length<=40){x.fillStyle=opts.color||'#4da3ff';
    points.forEach((p,i)=>{x.beginPath();x.arc(X(i),Y(p.value),3,0,7);x.fill();});}
  x.fillStyle='#9aa7b4';
  const idx=[0,Math.floor((points.length-1)/2),points.length-1];
  [...new Set(idx)].forEach(i=>{const t=points[i].label||'';
    x.fillText(t,Math.min(Math.max(X(i)-18,padL),W-padR-38),H-7);});
}
function barChart(id,items){
  const c=$(id),[x,W,H]=setupCanvas(c);x.clearRect(0,0,W,H);x.font='11px sans-serif';
  if(!items.length){x.fillStyle='#9aa7b4';x.fillText('日次レポートがまだありません',12,28);return;}
  const vals=items.map(i=>i.value),span=Math.max(0.5,...vals.map(v=>Math.abs(v)));
  const padL=44,padR=10,padT=16,padB=28,pw=W-padL-padR,ph=H-padT-padB,zero=padT+ph/2;
  const Y=v=>zero-v/span*(ph/2);
  x.strokeStyle='#46566a';x.beginPath();x.moveTo(padL,zero);x.lineTo(W-padR,zero);x.stroke();
  x.fillStyle='#9aa7b4';x.fillText('+'+fmt(span,1),4,padT+4);x.fillText('-'+fmt(span,1),4,H-padB+4);
  const bw=Math.min(54,pw/items.length*0.62);
  items.forEach((it,i)=>{const cx=padL+pw*(i+0.5)/items.length,y=Y(it.value);
    x.fillStyle=it.value>0?'#3ddc97':it.value<0?'#ff6b81':'#5a6a7a';
    const h=Math.max(2,Math.abs(zero-y));x.fillRect(cx-bw/2,Math.min(y,zero),bw,h);
    x.fillStyle='#9aa7b4';x.fillText(it.label,cx-18,H-8);});
}
"""


def page(title, body, script):
    return f"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title><meta name="theme-color" content="#111418">
<style>{CSS}</style></head>
<body><div class="wrap">{body}</div>
<script>{COMMON_JS}\n{script}</script></body></html>"""


BATTERY_BODY = """
<h1>温度・電池</h1>
<p class="sub">常駐端末のバッテリー温度と残量です。5分ごとに記録し、画面は30秒ごとに更新します。</p>
<div class="grid">
  <section class="card"><div class="label">バッテリー温度</div>
    <div class="big" id="temp">--<span class="unit">℃</span></div>
    <span class="badge" id="tempBadge">読み込み中</span>
    <div class="note" id="tempNote"></div></section>
  <section class="card"><div class="label">電池残量</div>
    <div class="big" id="pct">--<span class="unit">%</span></div>
    <div class="bar"><i id="pctBar" style="width:0%"></i></div>
    <div class="note" id="chargeNote">読み込み中</div></section>
</div>
<section class="card"><div class="label">温度の推移（直近24時間）</div>
<canvas id="tempChart"></canvas>
<div class="note" id="stats">読み込み中</div>
<div class="note">35℃で注意色、40℃で警告色、45℃で危険色になります。温度見張りの警告は40℃、自動停止は45℃です。</div></section>
"""

BATTERY_JS = """
const statusJa={FULL:'満充電',CHARGING:'充電中',DISCHARGING:'放電中',NOT_CHARGING:'充電していません',UNKNOWN:'状態不明'};
const pluggedJa={PLUGGED_AC:'AC電源に接続中',PLUGGED_USB:'USBに接続中',PLUGGED_WIRELESS:'ワイヤレス充電中',UNPLUGGED:'電源に接続していません'};
async function load(){
  try{
    const d=await (await fetch('/api/battery')).json(),b=d.current||{};
    const t=b.temperature;
    $('temp').innerHTML=(t==null?'--':fmt(t,1))+'<span class="unit">℃</span>';
    const badge=$('tempBadge');
    let level='ok',text='通常';
    if(t>=45){level='danger';text='危険：45℃以上';}
    else if(t>=40){level='danger';text='警告：40℃以上';}
    else if(t>=35){level='warn';text='注意：35℃以上';}
    badge.className='badge '+level;badge.textContent=t==null?'取得できません':text;
    $('temp').style.color=t>=40?'#ff6b81':t>=35?'#ffb84d':'#e8ecf1';
    $('tempNote').textContent=b.at?((b.source||'')+'：'+b.at.replace('T',' ')):'';
    $('pct').innerHTML=(b.percentage==null?'--':fmt(b.percentage,0))+'<span class="unit">%</span>';
    $('pctBar').style.width=Math.max(0,Math.min(100,b.percentage||0))+'%';
    $('pctBar').style.background=b.percentage<=20?'#ff6b81':b.percentage<=40?'#ffb84d':'#3ddc97';
    $('chargeNote').textContent=[statusJa[b.status]||b.status||'',pluggedJa[b.plugged]||b.plugged||'',
      b.health?'健康状態 '+b.health:''].filter(Boolean).join(' ／ ');
    const hist=(d.history||[]).map(r=>({label:r.time.slice(11,16),value:r.temperature}));
    const vals=hist.map(p=>p.value);
    lineChart('tempChart',hist,{color:t>=40?'#ff6b81':t>=35?'#ffb84d':'#4da3ff',decimals:0,
      lo:vals.length?Math.min(15,Math.floor(Math.min(...vals)-1)):15,
      hi:vals.length?Math.max(32,Math.ceil(Math.max(...vals)+2)):32,
      lines:[[35,'#ffb84d','35℃'],[40,'#ff6b81','40℃'],[45,'#ff3b30','45℃']]});
    const s=d.stats;
    const s48=d.stats48;
    $('stats').textContent=s?`24時間：最低 ${fmt(s.min,1)}℃ ／ 最高 ${fmt(s.max,1)}℃ ／ 平均 ${fmt(s.avg,1)}℃（${s.count}件）`+
      (s48?` ／ 48時間：最低 ${fmt(s48.min,1)}℃ ／ 最高 ${fmt(s48.max,1)}℃（${s48.count}件）`:''):'記録がまだありません';
  }catch(e){$('stats').textContent='読み込みに失敗しました';}
}
load();setInterval(load,30000);addEventListener('resize',load);
"""

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_body(self, body, ctype="text/html; charset=utf-8", code=200):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/battery"):
            self.send_body(page('温度・電池', BATTERY_BODY, BATTERY_JS))
        elif path == '/api/battery':
            self.send_body(json.dumps(battery_data(), ensure_ascii=False), "application/json")
        elif path == "/healthz":
            self.send_body("ok", "text/plain; charset=utf-8")
        else:
            self.send_body(page("見つかりません", "<h1>見つかりません</h1>", ""), code=404)


if __name__ == "__main__":
    threading.Thread(target=record_loop, daemon=True).start()
    print(f"battery-monitor listening on {HOST}:{PORT}", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
