# Zulip（チャット）

公式 docker-zulip 13.4-0 ベース。iPhone / PC から Tailscale 経由で使う。

| 項目 | 値 |
|---|---|
| URL | https://linux-home-server.tailbd1bae.ts.net （tailnet 内のみ） |
| ホスト側ポート | `127.0.0.1:8090` → コンテナ 80（外部には公開しない。HTTPS は `tailscale serve`） |
| データ | `/mnt/ssd/zulip/{postgres,data,rabbitmq,redis}` |
| DB の自動バックアップ | `/mnt/ssd/zulip/data/backups/`（Zulip が毎日作成） |

使用中のポート: SSH 22 / Immich 2283 / Zulip 8090(localhost) / Zulip HTTPS 443(tailscale serve)

## 初回セットアップ

```
sudo bash ../host/apply.sh      # SSD ディレクトリ作成・fstab・tailscale serve など
./gen_secrets.sh                # .env を作成（パスワードを自動生成）
vi .env                         # ZULIP_ADMIN_EMAIL を設定
docker compose up -d
docker compose logs -f zulip    # "Zulip is now running" 的なログが出るまで待つ（初回は数分）
docker compose exec -u zulip zulip /home/zulip/deployments/current/manage.py generate_realm_creation_link
```

出てきたリンクをブラウザで開き、組織と管理者アカウントを作る。

## 更新

`compose.yaml` のイメージタグを新しいバージョンに書き換えてから:

```
docker compose pull && docker compose up -d
```

メジャーバージョンを上げる前は公式の upgrading ドキュメントを確認すること。
