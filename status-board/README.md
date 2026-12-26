# 稼働状況（status-board）

Android端末（Termux）で今何が動いているかを確認するWebアプリです。Python標準ライブラリのみで動作し、外部CDNは使いません。公開用途ではなく、閉じたネットワーク内での利用を想定しています。

## 画面

- サービス一覧: タスク（名前）→説明→ポート番号→状態などの順に表示します。状態には稼働状態（ポート応答またはtmuxセッションの有無）、公開中かどうか（Funnelの公開パス）、自動起動に入っているかどうか、開始時刻を含みます。PCでは列見出し付きの表形式、スマホでは縦並びになります
- 端末の状態: 温度、電池残量と充電状態、メモリ、ストレージ、稼働時間、負荷
- 5秒ごとに自動更新します

サービスはtmuxセッション名で判別します。既知のセッションは表示名・説明・ポートを持ち、未知のセッションもそのまま一覧に出ます。既知のサービスが止まっている場合は「停止中」と表示されます。SSHとRemoteTailはtmux外のサービスとしてポート応答で確認します。

自動起動の判定は自動起動スクリプトからセッション名だけを読み取ります（起動コマンドの中身は表示しません）。公開中の判定は `tailscale funnel status` の結果から取得します。

## 使い方

```sh
python3 server.py
```

既定では `127.0.0.1:8805` で待ち受けます。同じネットワーク内の端末から開く場合は、待ち受けアドレスを指定してください。

```sh
STATUS_HOST=<端末のアドレス> STATUS_PORT=8805 python3 server.py
```

## 設定

| 環境変数 | 既定値 | 内容 |
|---|---|---|
| `STATUS_HOST` | `127.0.0.1` | 待ち受けアドレス |
| `STATUS_PORT` | `8805` | ポート |
| `STATUS_START_ALL` | `~/start-all.sh` | 自動起動スクリプト |
| `STATUS_TAILSCALE_BIN` | `~/tailscale-cli/tailscale` | tailscale CLI |
| `STATUS_TAILSCALE_SOCK` | `~/tailscale-cli/tailscaled.sock` | tailscaled ソケット |
| `STATUS_DESK_VARIANTS` | `~/overnight-desk/instances/variants.json` | Overnight Desk各台の条件分け（説明欄に表示） |

温度・電池は `termux-battery-status` が使える環境で表示されます。

## API

- `GET /api/status` サービス一覧と端末状態
- `GET /healthz` 稼働確認
