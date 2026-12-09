# home_server
自宅サーバ

| ディレクトリ | 内容 |
|---|---|
| `immich/` | 写真サーバ Immich（:2283） |
| `zulip/` | チャット Zulip（127.0.0.1:8090 → tailscale serve で HTTPS） |
| `agent/` | Zulip 経由で Claude Code を使う個人エージェント |
| `host/` | ホスト側の設定（fstab、Docker、tailscale serve。要 sudo） |

データはすべて `/mnt/ssd` 配下に置く。
