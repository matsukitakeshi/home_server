#!/usr/bin/env bash
set -euo pipefail

cd /home/matsu/home_server/immich

echo "===== START $(date -Is) ====="
echo "USER=$(whoami)"
echo "PATH=$PATH"

docker compose pull
docker compose up -d

echo "===== SUCCESS $(date -Is) ====="

