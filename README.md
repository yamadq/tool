# tool

自作の小さなWebアプリ集です。多くはPython標準ライブラリのみで動き、常駐端末（Android + Termux等）や自宅サーバーで使うことを想定しています。尚、AIを用いて開発したためガバ要素はあるかもしれません。

## 一覧

| フォルダ | 内容 |
|---|---|
| [app-hub](app-hub/) | アプリ入口ハブ。ジャンル分け・並び替え・表示/非表示・合言葉ゲート付きのアプリ一覧ページ |
| [keiba-paper](keiba-paper/) | 競馬ペーパー版。仮想資金のみで買い目戦略の回収率を実測するアプリ（馬券購入機能なし） |
| [music-player](music-player/) | 音楽プレイヤー。ブラウザから選曲し、端末本体（Bluetoothスピーカー含む）で再生 |
| [team-tasks](team-tasks/) | チームタスク。担当者の色で分かる共有タスク管理（ESP32ボード用スケッチ付き） |
| [shopping-memo](shopping-memo/) | shopmemo。家族で共有する買い物メモ |
| [file-box](file-box/) | ファイル置き場。ブラウザでファイルの一覧・アップロード・ダウンロード |
| [battery-monitor](battery-monitor/) | 温度・電池。バッテリー温度と残量の表示・記録 |
| [status-board](status-board/) | 稼働状況。Android端末（Termux）のサービス稼働と端末状態の一覧 |
| [android-watchdog](android-watchdog/) | Android常駐端末の自動復旧。落ちたtmuxセッションを検知して立て直す |
| [android-backup](android-backup/) | Android常駐端末データの毎日バックアップ（Google Drive、7世代） |

## 共通の注意

- 認証のないアプリは、信頼できるネットワーク内（VPN内など）でのみ使ってください。インターネットへ公開する場合は、各READMEの注意書きに従い、HTTPS化と認証を併用してください。
- 設定ファイル（`hub_config.json`、`auth.json`等）やデータファイルには秘密情報や個人データが入る場合があります。リポジトリには入れないでください。

## Android端末での前提

特定機種専用のコードはありません。Androidで使う場合は、Termux（+ 必要に応じてTermux:API、tmux、mpv）が入っていれば、機種を問わず動く想定です。

- `battery-monitor`、`status-board`、`android-watchdog` の温度・電池取得は `termux-battery-status`（Termux:API）を使います。無い環境ではその項目だけ表示されません。
- `music-player` は再生にmpv、音量に `termux-volume`（Termux:API）を使います。曲フォルダの既定は `~/storage/shared/Music` で、環境変数で変更できます。
- `file-box` の公開フォルダ既定は `~/storage/shared` で、環境変数で変更できます。
- ポート番号の既定値は各README参照。環境変数や引数で変更できます。
- `app-hub` と `status-board` の初期アプリ一覧は作者環境の例です。自分の環境に合わせて編集してください。

## 利用上の注意

- 本ソフトウェアは自己責任で使用してください。使用によって生じた損害等について、作者は責任を負いません。
- `keiba-paper` は仮想資金による記録・検証用アプリです。実馬券の購入・投票機能はありません。なお、20歳未満の方は馬券を購入できません。
- 各アプリを公開する場合は、公開範囲や認証の設定が適切かどうかを使用者自身で確認してください。認証のないアプリをインターネットへ公開しないでください。

## ライセンス

[MIT License](LICENSE)
