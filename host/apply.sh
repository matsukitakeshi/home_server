#!/usr/bin/env bash
# ホスト側の下準備（要 sudo）。何度実行しても同じ結果になるようにしてある。
#   sudo bash host/apply.sh
set -euo pipefail
cd "$(dirname "$0")"

SSD_UUID="b9abc11c-c840-489d-b7ef-6a07842dff03"
USER_NAME="matsu"

if [[ $EUID -ne 0 ]]; then echo "sudo で実行してください"; exit 1; fi

echo "== 1. /mnt/ssd を fstab に登録 =="
if grep -q "$SSD_UUID" /etc/fstab; then
  echo "登録済み"
else
  cp -a /etc/fstab "/etc/fstab.bak.$(date +%Y%m%d%H%M%S)"
  echo "UUID=$SSD_UUID /mnt/ssd ext4 defaults,nofail,x-systemd.device-timeout=30s 0 2" >> /etc/fstab
  systemctl daemon-reload
  findmnt --verify --tab-file /etc/fstab
  echo "追加しました"
fi

echo "== 1b. SSD 上のデータディレクトリ作成 =="
mountpoint -q /mnt/ssd || { echo "/mnt/ssd がマウントされていません"; exit 1; }
install -d -o "$USER_NAME" -g "$USER_NAME" /mnt/ssd/zulip /mnt/ssd/agent
sudo -u "$USER_NAME" mkdir -p /mnt/ssd/zulip/{postgres,data,rabbitmq,redis} \
  /mnt/ssd/agent/{workspace,logs}
ls -la /mnt/ssd/zulip /mnt/ssd/agent

echo "== 2. docker.service を SSD マウント後に起動 =="
install -D -m 644 docker-wait-ssd.conf /etc/systemd/system/docker.service.d/wait-ssd.conf
systemctl daemon-reload

echo "== 3. Docker ログのローテーション =="
if [[ -f /etc/docker/daemon.json ]] && ! cmp -s daemon.json /etc/docker/daemon.json; then
  echo "既存の /etc/docker/daemon.json と内容が違うので上書きしません。手動でマージしてください"; exit 1
fi
install -m 644 daemon.json /etc/docker/daemon.json
echo "※ ログ設定は新しく作られるコンテナから有効。反映には Docker の再起動が必要（Immich も一瞬止まって自動復帰します）:"
echo "   sudo systemctl restart docker"

echo "== 4. ユーザーサービスを起動時に動かす（agent 用） =="
loginctl enable-linger "$USER_NAME"

echo "== 4b. Python venv（agent 用） =="
apt-get install -y -q python3.12-venv >/dev/null && echo "ok"

echo "== 5. Tailscale の HTTPS で Zulip を公開（tailnet 内のみ） =="
tailscale serve --bg --https=443 http://127.0.0.1:8090 || echo "※ tailnet の HTTPS 証明書が無効なため失敗。管理画面 DNS → HTTPS Certificates を有効化してから再実行"
tailscale serve status

echo "完了"
