#!/usr/bin/env python3
"""常駐端末のデータだけを毎日Google Driveへバックアップする。

コード（GitHubにあるもの）、既にDriveへ同期済みのもの、再生成できるものは
対象にしない。消えたら困るDB・設定・データだけを1つのtar.gzにまとめる。
通知は出さず、結果はログファイルにだけ記録する。AIのトークンは使わない。

設定ファイル（JSON）の例:
{
  "ssh_command": ["/path/to/ssh-wrapper.sh"],
  "drive_folder_id": "<Google DriveフォルダID>",
  "keep_generations": 7,
  "run_after_hour": 7
}
"""
import argparse
import datetime
import hashlib
import json
import os
import subprocess
import sys
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(HERE, "backup.log")
STATE = os.path.join(HERE, "state.json")
DRIVE_CLI = "/opt/hatch/bin/hatch_gws_cli"

# 端末側で実行する収集スクリプト。標準出力にアーカイブのパス・サイズ・sha256を出す。
REMOTE_COLLECT = r'''
import glob, hashlib, os, shutil, sqlite3, tarfile, tempfile
home = os.path.expanduser("~")
stage = tempfile.mkdtemp(prefix="backup-stage-", dir=home)
def put(src, rel):
    if not os.path.exists(src):
        return
    dst = os.path.join(stage, rel)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copy2(src, dst)
def put_db(src, rel):
    if not os.path.exists(src):
        return
    dst = os.path.join(stage, rel)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    con = sqlite3.connect("file:%s?mode=ro" % src, uri=True)
    out = sqlite3.connect(dst)
    con.backup(out)
    out.close(); con.close()
for i in range(1, 6):
    base = "overnight-desk/instances/desk%d" % i
    put_db(os.path.join(home, base, "data/desk.db"), base + "/data/desk.db")
    for p in glob.glob(os.path.join(home, base, "logs/reports/*.json")):
        put(p, os.path.join(base, "logs/reports", os.path.basename(p)))
    for p in glob.glob(os.path.join(home, base, "vault/**/*.md"), recursive=True):
        put(p, os.path.relpath(p, home))
for rel in [
    "overnight-desk/instances/variants.json",
    "overnight-desk/logs/night_summary.json",
    "overnight-desk/logs/balance_watch_state.json",
    "team-tasks/data.json", "team-tasks/auth.json",
    "shopping-memo/data.json", "shopping-memo/auth.json",
    "app-hub/hub_config.json",
    "battery-monitor/battery_history.csv",
    "yukikaki/data.json",
    "start-all.sh", "battery-watch.sh", "watchdog-recover.sh",
]:
    put(os.path.join(home, rel), rel)
for p in glob.glob(os.path.join(home, "overnight-desk/logs/reports/*.json")):
    put(p, "overnight-desk/logs/reports/" + os.path.basename(p))
for p in glob.glob(os.path.join(home, "overnight-desk/vault/**/*.md"), recursive=True):
    put(p, os.path.relpath(p, home))
archive = os.path.join(home, ".backup-archive.tar.gz")
with tarfile.open(archive, "w:gz", compresslevel=9) as tf:
    tf.add(stage, arcname="android-data")
shutil.rmtree(stage, ignore_errors=True)
h = hashlib.sha256()
with open(archive, "rb") as f:
    for chunk in iter(lambda: f.read(1 << 20), b""):
        h.update(chunk)
print(archive)
print(os.path.getsize(archive))
print(h.hexdigest())
'''


def log(msg):
    ts = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    line = f"{ts} {msg}"
    print(line)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    # ログが大きくなったら末尾だけ残す
    try:
        if os.path.getsize(LOG) > 200_000:
            with open(LOG, encoding="utf-8") as f:
                tail = f.readlines()[-500:]
            with open(LOG, "w", encoding="utf-8") as f:
                f.writelines(tail)
    except OSError:
        pass


def drive(*args):
    r = subprocess.run([DRIVE_CLI, "drive", *args],
                       capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        raise RuntimeError(f"drive {' '.join(args[:2])} failed: {r.stderr.strip()[:300]}")
    return json.loads(r.stdout) if r.stdout.strip() else {}


def list_backups(folder_id):
    q = f"'{folder_id}' in parents and name contains 'android-backup-' and trashed=false"
    res = drive("files", "list", "--params",
                json.dumps({"q": q, "pageSize": 100,
                            "fields": "files(id,name,size,modifiedTime)"}))
    files = res.get("files", [])
    files.sort(key=lambda f: f["name"], reverse=True)
    return files


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--force", action="store_true", help="時刻・当日済みチェックを無視する")
    args = ap.parse_args()
    with open(args.config, encoding="utf-8") as f:
        cfg = json.load(f)
    now = datetime.datetime.now(ZoneInfo(cfg.get("timezone", "Asia/Tokyo")))
    today = now.strftime("%Y-%m-%d")
    name = f"android-backup-{today}.tar.gz"

    state = {}
    if os.path.exists(STATE):
        with open(STATE, encoding="utf-8") as f:
            state = json.load(f)
    if not args.force:
        if state.get("last_success_date") == today:
            log("skip: already done today")
            return 0
        if now.hour < int(cfg.get("run_after_hour", 7)):
            log("skip: before run_after_hour")
            return 0

    # 既にDriveにある同日分はコピーしない
    existing = list_backups(cfg["drive_folder_id"])
    if any(f["name"] == name for f in existing) and not args.force:
        log(f"skip: {name} already in Drive")
        state["last_success_date"] = today
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump(state, f)
        return 0

    # 端末側でアーカイブを作る
    r = subprocess.run(cfg["ssh_command"] + ["python3", "-"],
                       input=REMOTE_COLLECT, capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        log(f"error: remote collect failed: {r.stderr.strip()[:300]}")
        return 1
    remote_path, size, sha = r.stdout.strip().splitlines()[-3:]

    # 取得して検証
    local = os.path.join(HERE, name)
    with open(local, "wb") as out:
        r = subprocess.run(cfg["ssh_command"] + [f"cat {remote_path}"],
                           stdout=out, stderr=subprocess.PIPE, timeout=300)
    if r.returncode != 0:
        log(f"error: download failed: {r.stderr.decode(errors='replace')[:300]}")
        return 1
    h = hashlib.sha256()
    with open(local, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    if h.hexdigest() != sha or os.path.getsize(local) != int(size):
        log("error: checksum/size mismatch after download")
        return 1
    subprocess.run(cfg["ssh_command"] + [f"rm -f {remote_path}"],
                   capture_output=True, timeout=60)

    # Driveへアップロード（同名があれば置き換えず、別名で上げて古い方を世代整理に回す）
    up = subprocess.run([DRIVE_CLI, "drive", "+upload", os.path.abspath(local),
                         "--parent", cfg["drive_folder_id"], "--name", name],
                        capture_output=True, text=True, timeout=600)
    if up.returncode != 0:
        log(f"error: upload failed: {up.stderr.strip()[:300]}")
        return 1
    uploaded = json.loads(up.stdout) if up.stdout.strip() else {}
    os.remove(local)

    # 世代整理: 新しい順に keep 件残し、古いものはゴミ箱へ
    keep = int(cfg.get("keep_generations", 7))
    files = list_backups(cfg["drive_folder_id"])
    trashed = 0
    for f in files[keep:]:
        drive("files", "update", "--params", json.dumps({"fileId": f["id"]}),
              "--json", json.dumps({"trashed": True}))
        trashed += 1

    state.update({"last_success_date": today, "last_file": name,
                  "last_size": int(size), "last_sha256": sha,
                  "drive_file_id": uploaded.get("id")})
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    log(f"ok: {name} {int(size)} bytes, generations kept={min(len(files), keep)}, trashed={trashed}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
