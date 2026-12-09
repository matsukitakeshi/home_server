#!/usr/bin/env bash
# Immich の PostgreSQL データを ルート(./postgres) から SSD へ移す。1回だけ使う。
#   sudo bash immich/move_db_to_ssd.sh
# 元の ./postgres は削除しない（動作確認後に手動で消す）。
set -euo pipefail
cd "$(dirname "$0")"
DEST=/mnt/ssd/immich/postgres-data

[[ $EUID -eq 0 ]] || { echo "sudo で実行してください"; exit 1; }
mountpoint -q /mnt/ssd || { echo "/mnt/ssd がマウントされていません"; exit 1; }
grep -q '^DB_DATA_LOCATION=./postgres$' .env || { echo ".env の DB_DATA_LOCATION が想定と違うので中止"; exit 1; }
[[ ! -e "$DEST" ]] || { echo "$DEST が既にあるので中止"; exit 1; }

echo "== 念のため論理バックアップ =="
sudo -u matsu ./backup_database.sh

echo "== Immich 停止 =="
docker compose stop

echo "== コピー =="
rsync -aHAX --numeric-ids ./postgres/ "$DEST/"
cp -a .env ".env.bak.$(date +%Y%m%d%H%M%S)"
sed -i "s|^DB_DATA_LOCATION=./postgres$|DB_DATA_LOCATION=$DEST|" .env

echo "== Immich 起動 =="
docker compose up -d
sleep 20
docker compose ps
echo "Immich にログインして写真が見えるか確認してください。問題なければ ./postgres を削除してOK"
echo "戻す場合: docker compose stop; .env.bak.* を .env に戻す; docker compose up -d"
