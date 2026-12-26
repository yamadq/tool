#!/usr/bin/env python3
"""常駐端末の自動復旧ウォッチドッグ。

定期実行（30分ごとを想定）でSSH経由にtmuxセッションとポートを確認し、
落ちていれば復旧する。SSH自体が死んでいる場合は、リモート操作経由で
端末側のターミナルアプリを起こし、端末側の自動復旧（.bashrc経由）に任せる。

通知は出さない。結果はログファイルにだけ記録する。
接続先などの固有情報は設定ファイル（JSON）に置き、このコードには含めない。

設定ファイルの例:
{
  "host": "<端末のアドレス>",
  "ssh_user": "<ユーザー名>",
  "ssh_port": 8022,
  "ssh_key": "~/.ssh/id_ed25519",
  "proxy_connect_script": "<プロキシ接続スクリプトのパス（任意）>",
  "remotetail_port": 5555,
  "remotetail_token_file": "<トークンファイルのパス>",
  "terminal_activity": "com.termux/.app.TermuxActivity",
  "expected_sessions": ["desk1", "..."],
  "port_checks": {"apphub": 8800},
  "temp_limit_c": 45,
  "log_file": "<ログファイルのパス>",
  "state_file": "<状態ファイルのパス>",
  "local_pause_file": "<一時停止ファイルのパス>"
}
"""
import argparse
import base64
import json
import os
import socket
import struct
import subprocess
import sys
import time
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse

JST = timezone(timedelta(hours=9))


def now_str():
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S")


class Watchdog:
    def __init__(self, cfg):
        self.cfg = cfg
        self.log_file = os.path.expanduser(cfg["log_file"])
        self.state_file = os.path.expanduser(cfg["state_file"])
        os.makedirs(os.path.dirname(self.log_file), exist_ok=True)

    def log(self, msg):
        line = f"[{now_str()}] {msg}"
        with open(self.log_file, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        # ログが膨らみすぎたら末尾だけ残す
        try:
            if os.path.getsize(self.log_file) > 200_000:
                with open(self.log_file, encoding="utf-8") as f:
                    lines = f.readlines()[-500:]
                with open(self.log_file, "w", encoding="utf-8") as f:
                    f.writelines(lines)
        except OSError:
            pass
        print(line)

    def save_state(self, state):
        state["last_run"] = now_str()
        with open(self.state_file, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)

    # ---- SSH ----
    def ssh(self, remote_cmd, timeout=30):
        cfg = self.cfg
        cmd = [
            "ssh", "-i", os.path.expanduser(cfg["ssh_key"]),
            "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"ConnectTimeout={min(timeout, 20)}",
        ]
        proxy_script = cfg.get("proxy_connect_script")
        if proxy_script:
            cmd += ["-o", f"ProxyCommand=python3 {os.path.expanduser(proxy_script)} %h %p"]
        cmd += ["-p", str(cfg.get("ssh_port", 8022)),
                f"{cfg['ssh_user']}@{cfg['host']}", remote_cmd]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            return r.returncode, r.stdout.strip(), r.stderr.strip()
        except subprocess.TimeoutExpired:
            return -1, "", "timeout"

    def remote_status(self):
        """セッション一覧・温度・一時停止フラグを1回のSSHで取る。"""
        cmd = (
            "echo SESSIONS; tmux ls -F '#{session_name}' 2>/dev/null; "
            "echo TEMP; termux-battery-status 2>/dev/null | grep -o '\"temperature\": *[0-9.]*' | grep -o '[0-9.]*$'; "
            "echo PAUSE; [ -f ~/watchdog-pause ] && echo yes || echo no; "
            "echo END"
        )
        rc, out, err = self.ssh(cmd)
        if rc != 0:
            return None, err or f"ssh rc={rc}"
        sessions, temp, pause, section = [], None, False, None
        for line in out.splitlines():
            line = line.strip()
            if line in ("SESSIONS", "TEMP", "PAUSE", "END"):
                section = line
            elif section == "SESSIONS" and line:
                sessions.append(line)
            elif section == "TEMP" and line:
                try:
                    temp = float(line)
                except ValueError:
                    pass
            elif section == "PAUSE":
                pause = line == "yes"
        return {"sessions": sessions, "temp": temp, "pause": pause}, None

    # ---- ポート確認（プロキシ経由HTTP） ----
    def http_status(self, port, timeout=8):
        host = self.cfg["host"]
        try:
            proxy = os.environ.get("HTTPS_PROXY", "")
            if proxy and self.cfg.get("proxy_connect_script"):
                proxy = proxy.rsplit(":", 1)[0] + ":3130"
                u = urlparse(proxy)
                s = socket.create_connection((u.hostname, u.port), timeout=timeout)
                auth = base64.b64encode(f"{u.username}:{u.password}".encode()).decode()
                s.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n"
                          f"Proxy-Authorization: Basic {auth}\r\n\r\n".encode())
                buf = b""
                while b"\r\n\r\n" not in buf:
                    d = s.recv(4096)
                    if not d:
                        break
                    buf += d
                if b" 200" not in buf.split(b"\r\n")[0]:
                    s.close()
                    return None
            else:
                s = socket.create_connection((host, port), timeout=timeout)
            s.settimeout(timeout)
            s.sendall(f"GET / HTTP/1.0\r\nHost: {host}\r\n\r\n".encode())
            data = s.recv(4096).decode(errors="replace")
            s.close()
            parts = data.split(" ", 2)
            return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
        except OSError:
            return None

    def check_ports(self):
        bad = {}
        for session, port in self.cfg.get("port_checks", {}).items():
            code = self.http_status(port)
            if code is None or code >= 500:
                bad[session] = (port, code)
        return bad

    # ---- RemoteTail ----
    def remotetail_shell(self, command, timeout=20):
        cfg = self.cfg
        token_file = cfg.get("remotetail_token_file")
        if not token_file:
            return None
        try:
            token = open(os.path.expanduser(token_file)).read().strip()
        except OSError:
            return None
        host, port = cfg["host"], cfg.get("remotetail_port", 5555)
        try:
            proxy = os.environ.get("HTTPS_PROXY", "")
            if proxy and cfg.get("proxy_connect_script"):
                proxy = proxy.rsplit(":", 1)[0] + ":3130"
                u = urlparse(proxy)
                s = socket.create_connection((u.hostname, u.port), timeout=timeout)
                auth = base64.b64encode(f"{u.username}:{u.password}".encode()).decode()
                s.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n"
                          f"Proxy-Authorization: Basic {auth}\r\n\r\n".encode())
                buf = b""
                while b"\r\n\r\n" not in buf:
                    d = s.recv(4096)
                    if not d:
                        break
                    buf += d
                if b" 200" not in buf.split(b"\r\n")[0]:
                    return None
                rest = buf.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in buf else b""
            else:
                s = socket.create_connection((host, port), timeout=timeout)
                rest = b""
            s.settimeout(timeout)
            state = {"buf": rest}

            def read_exact(n):
                while len(state["buf"]) < n:
                    d = s.recv(65536)
                    if not d:
                        raise EOFError
                    state["buf"] += d
                out, state["buf"] = state["buf"][:n], state["buf"][n:]
                return out

            def send(flags, payload):
                if isinstance(payload, str):
                    payload = payload.encode()
                s.sendall(b"RT01" + struct.pack(">II", flags, len(payload)) + payload)

            def read_frame():
                hdr = read_exact(12)
                flags, length = struct.unpack(">II", hdr[4:12])
                return flags, read_exact(length) if length else b""

            send(1, json.dumps({"token": token}))
            read_frame()  # auth応答
            send(1, json.dumps({"type": "shell", "command": command}))
            out = []
            for _ in range(20):
                flags, payload = read_frame()
                out.append(payload.decode(errors="replace"))
                if flags & 4 or b'"done"' in payload:
                    break
            s.close()
            return "".join(out)
        except (OSError, EOFError):
            return None

    def remotetail_temp(self):
        out = self.remotetail_shell("dumpsys battery | grep -i temperature")
        if not out:
            return None
        for tok in out.replace(":", " ").split():
            if tok.isdigit():
                return int(tok) / 10.0
        return None

    # ---- 復旧 ----
    def recover_via_ssh(self, missing, bad_ports):
        """SSHが生きている場合: 孤児プロセス処理＋start-all.sh。"""
        kill_sessions = [s for s in bad_ports if s not in missing]
        parts = ["termux-wake-lock 2>/dev/null"]
        if "webdav" in missing:
            # tmux外で生き残ったWebDAV（孤児）を止めてから立て直す
            parts.append("pkill -f '[r]clone serve webdav' 2>/dev/null; sleep 1")
        for s in kill_sessions:
            parts.append(f"tmux kill-session -t {s} 2>/dev/null")
        parts.append("~/start-all.sh")
        rc, out, err = self.ssh("; ".join(parts), timeout=60)
        self.log(f"復旧実行(SSH): missing={missing} bad_ports={list(bad_ports)} rc={rc}"
                 + (f" err={err[:200]}" if err else ""))

    def recover_via_remotetail(self):
        """SSHが死んでいる場合: ターミナルアプリを起こす。
        端末側 .bashrc の自動復旧が wake-lock / sshd / start-all.sh を行う。"""
        activity = self.cfg.get("terminal_activity", "com.termux/.app.TermuxActivity")
        out = self.remotetail_shell(f"am start -n {activity}")
        if out is None:
            self.log("復旧失敗: RemoteTailにも接続できない")
            return False
        self.log("復旧実行(RemoteTail): ターミナルアプリを起動した")
        return True

    def run(self, check_only=False):
        cfg = self.cfg
        expected = cfg["expected_sessions"]
        temp_limit = cfg.get("temp_limit_c", 45)

        pause_file = cfg.get("local_pause_file")
        if pause_file and os.path.exists(os.path.expanduser(pause_file)):
            self.log("一時停止中（ローカルPAUSEDファイル）のため何もしない")
            self.save_state({"result": "paused_local"})
            return 0

        status, err = self.remote_status()
        if status is None:
            self.log(f"SSH接続不可: {err}")
            temp = self.remotetail_temp()
            if temp is not None and temp >= temp_limit:
                self.log(f"温度{temp}℃（上限{temp_limit}℃）のため復旧しない")
                self.save_state({"result": "ssh_down_hot", "temp": temp})
                return 0
            if check_only:
                self.save_state({"result": "ssh_down_check_only", "temp": temp})
                return 0
            if self.recover_via_remotetail():
                for wait in (15, 20, 25):
                    time.sleep(wait)
                    status, err = self.remote_status()
                    if status is not None:
                        break
                if status is None:
                    self.log("復旧後もSSH接続不可。次回に再試行する")
                    self.save_state({"result": "recover_failed_ssh", "temp": temp})
                    return 0
                self.log("SSH復旧を確認した")
            else:
                self.save_state({"result": "recover_failed_remotetail", "temp": temp})
                return 0

        sessions = status["sessions"]
        missing = [s for s in expected if s not in sessions]
        temp = status["temp"]

        if status["pause"]:
            self.log(f"一時停止中（端末側watchdog-pause）のため何もしない missing={missing}")
            self.save_state({"result": "paused_remote", "missing": missing, "temp": temp})
            return 0

        bad_ports = {}
        if not missing:
            bad_ports = self.check_ports()
            if bad_ports:
                time.sleep(5)
                bad_ports = self.check_ports()  # 一過性でないか再確認

        if not missing and not bad_ports:
            self.log(f"正常: セッション{len(sessions)}/{len(expected)} 温度{temp}℃")
            self.save_state({"result": "ok", "sessions": len(sessions), "temp": temp})
            return 0

        self.log(f"異常検出: missing={missing} bad_ports={bad_ports} 温度{temp}℃")
        if temp is not None and temp >= temp_limit:
            self.log(f"温度{temp}℃（上限{temp_limit}℃）のため復旧しない（高温時の自動停止を邪魔しない）")
            self.save_state({"result": "hot_skip", "missing": missing, "temp": temp})
            return 0
        if check_only:
            self.save_state({"result": "abnormal_check_only", "missing": missing,
                             "bad_ports": {k: v[0] for k, v in bad_ports.items()}, "temp": temp})
            return 0

        self.recover_via_ssh(missing, bad_ports)
        time.sleep(20)
        status2, err2 = self.remote_status()
        if status2 is None:
            self.log(f"復旧後の確認でSSH接続不可: {err2}")
            self.save_state({"result": "recover_unconfirmed", "missing": missing})
            return 0
        missing2 = [s for s in expected if s not in status2["sessions"]]
        bad2 = self.check_ports() if not missing2 else {}
        if not missing2 and not bad2:
            self.log(f"復旧完了: セッション{len(status2['sessions'])}/{len(expected)} ポート正常")
            self.save_state({"result": "recovered", "missing_before": missing, "temp": temp})
        else:
            self.log(f"復旧未完了: missing={missing2} bad_ports={bad2}。次回に再試行する")
            self.save_state({"result": "recover_partial", "missing": missing2,
                             "bad_ports": {k: v[0] for k, v in bad2.items()}})
        return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--check-only", action="store_true", help="確認のみで復旧しない")
    args = ap.parse_args()
    with open(os.path.expanduser(args.config), encoding="utf-8") as f:
        cfg = json.load(f)
    return Watchdog(cfg).run(check_only=args.check_only)


if __name__ == "__main__":
    sys.exit(main())
