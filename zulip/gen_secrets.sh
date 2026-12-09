#!/usr/bin/env bash
# .env を作り、空のパスワード欄をランダム値で埋める（既存の値は変更しない）
set -euo pipefail
cd "$(dirname "$0")"
[[ -f .env ]] || cp .env.example .env
chmod 600 .env
for key in ZULIP__POSTGRES_PASSWORD ZULIP__MEMCACHED_PASSWORD ZULIP__RABBITMQ_PASSWORD \
           ZULIP__REDIS_PASSWORD ZULIP__SECRET_KEY ZULIP__EMAIL_PASSWORD; do
  if grep -qE "^${key}=$" .env; then
    val=$(openssl rand -hex 32)
    sed -i "s|^${key}=$|${key}=${val}|" .env
    echo "generated: ${key}"
  fi
done
