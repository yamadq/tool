# ~/.bashrc に追記する自動復旧の呼び出し。
# tmux内とSSH接続時は実行しない（ターミナルアプリを直接開いた時だけ）。
if [ -z "$TMUX" ] && [ -z "$SSH_CONNECTION" ] && [ -x "$HOME/watchdog-recover.sh" ]; then
  ( "$HOME/watchdog-recover.sh" >/dev/null 2>&1 & )
fi
