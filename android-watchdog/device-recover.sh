#!/data/data/com.termux/files/usr/bin/bash
# 端末側の自動復旧。ターミナルアプリ起動時（.bashrc経由）に呼ばれる。
# 一時停止ファイル ~/watchdog-pause がある場合と高温時は何もしない。
# 通知は出さず、~/watchdog.log にだけ記録する。

EXPECTED="desk1 desk2 desk3 desk4 desk5 apphub balwatch battery deskperf filebox saihaza shopmemo statusboard teamtasks tsfunnel watch webdav"
TEMP_LIMIT=45
LOG="$HOME/watchdog.log"
LOCK="$HOME/.watchdog-recover.lock"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >> "$LOG"; }

# 多重実行防止（mkdirは原子的に失敗する）
mkdir "$LOCK" 2>/dev/null || exit 0
trap 'rmdir "$LOCK" 2>/dev/null' EXIT

[ -f "$HOME/watchdog-pause" ] && { log "一時停止中のため何もしない"; exit 0; }

# 既に全セッション揃っていれば何もしない（通常のターミナル起動を邪魔しない）
missing=""
for s in $EXPECTED; do
  tmux has-session -t "$s" 2>/dev/null || missing="$missing $s"
done
sshd_running=0
pgrep -x sshd >/dev/null 2>&1 && sshd_running=1
if [ -z "$missing" ] && [ "$sshd_running" = 1 ]; then
  exit 0
fi

# 高温時は復旧しない（高温時の自動停止を邪魔しない）
temp=$(timeout 10 termux-battery-status 2>/dev/null | grep -o '"temperature": *[0-9.]*' | grep -o '[0-9.]*$')
if [ -n "$temp" ] && awk "BEGIN{exit !($temp >= $TEMP_LIMIT)}"; then
  log "温度${temp}℃のため復旧しない missing:$missing"
  exit 0
fi

log "復旧開始 missing:$missing sshd_running=$sshd_running temp=${temp:-不明}℃"

termux-wake-lock 2>/dev/null

# tmux外で生き残ったWebDAV（孤児）があれば止めてから立て直す
case " $missing " in
  *" webdav "*)
    pkill -f '[r]clone serve webdav' 2>/dev/null
    sleep 1
    ;;
esac

[ "$sshd_running" = 1 ] || sshd 2>/dev/null

"$HOME/start-all.sh" >> "$LOG" 2>&1

sleep 5
still=""
for s in $EXPECTED; do
  tmux has-session -t "$s" 2>/dev/null || still="$still $s"
done
if [ -z "$still" ]; then
  log "復旧完了: 全セッション起動"
else
  log "復旧未完了 missing:$still"
fi
