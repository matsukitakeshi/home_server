# Zulip エージェント（Zulip → Claude Code）

Bot に DM（またはチャンネルで `@Bot` メンション）すると、このサーバの Claude Code が作業して同じ会話に返信する。

## 仕組み

- Zulip の Real-time Events API で新着を受信（受信用ポートは持たない）
- 依頼は SQLite（`/mnt/ssd/agent/agent.db`）に `message_id` をキーに記録し、1件ずつ実行
- 会話キーごとに Claude のセッションを継続（`--resume`）
  - DM: 参加者ID の組。最後の発言から 6 時間空くと新しいセッション
  - チャンネル: チャンネルID + トピック
- 返信は「⏳ 作業中…」を投稿し、数秒おきに進捗で更新、最後に結果で上書き
- 依頼メッセージには 👀（受付）→ ✅ / ❌ のリアクション
- 実行中に落ちたジョブは自動で再実行せず、再起動時に通知する
- 許可した送信者（`AGENT_ALLOWED_SENDERS`）以外の依頼は無視

## 添付ファイル

- 自分 → Claude: Zulip に添付したファイルは `/tmp/zulip-agent/<メッセージID>/in/` にダウンロードされ、依頼文中のリンクはそのパスに置き換えて渡される
- Claude → 自分: Claude が `/tmp/zulip-agent/<メッセージID>/out/` に置いたファイルは返信に添付される（画像はプレビュー表示、最大10件・各25MB）
- `/tmp/zulip-agent` の中身は3日で自動削除

## コマンド

| 送信内容 | 動作 |
|---|---|
| `/new` | この会話のセッションを捨てて新しく始める |
| `/cd <path>` | この会話の作業ディレクトリを変更（新しいセッションになる） |
| `/status` | セッションID・作業ディレクトリ・待ち件数を表示 |
| `/restart` | エージェントを再起動（agent.py を変更した後に使う） |

## 作業ディレクトリ

既定は `/home/matsu`。新しく作るものは `~/workspace/`（実体は SSD）に作るよう `system-prompt.md` で指示している。

## 権限

`matsu` ユーザーで `--permission-mode bypassPermissions`。
`claude-settings.json` の deny で sudo、Immich/ボリュームの削除などを止めている。
Claude はプランのログインで動く（`run_claude.sh` で `ANTHROPIC_API_KEY` を外している）。

## データ

| パス | 内容 |
|---|---|
| `/mnt/ssd/agent/agent.db` | 依頼・セッション対応 |
| `/mnt/ssd/agent/zuliprc` | Bot の認証情報 |
| `/mnt/ssd/agent/workspace/` | 新規プロジェクト置き場（`~/workspace` からリンク） |
| `/mnt/ssd/agent/logs/agent.log` | ログ |

## セットアップ

1. Zulip の 設定 → 個人設定 → Bot → 「Bot を追加」で **Generic bot** を作成し、zuliprc をダウンロード
2. `/mnt/ssd/agent/zuliprc` に置いて `chmod 600`
3. 環境構築
   ```
   cp .env.example .env    # AGENT_ALLOWED_SENDERS に自分の Zulip メールアドレス
   python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
   mkdir -p ~/.config/systemd/user
   ln -sf "$PWD/zulip-agent.service" ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now zulip-agent
   ```
4. ログ: `tail -f /mnt/ssd/agent/logs/agent.log`
