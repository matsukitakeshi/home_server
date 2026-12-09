#!/usr/bin/env bash
# Zulip agent から呼ばれる Claude Code 起動ラッパー。
#   run_claude.sh new    <session_id>   新規セッション（ID を先に決める）
#   run_claude.sh resume <session_id>   既存セッションの続き
# 依頼本文は標準入力で受け取る。カレントディレクトリは呼び出し側が設定する。
set -euo pipefail

mode="$1"
session_id="$2"
here="$(cd "$(dirname "$0")" && pwd)"

# プランのログインで動かす。API キーがあると従量課金側が使われるので必ず外す
unset ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN

args=(-p --output-format stream-json --verbose
      --permission-mode bypassPermissions
      --settings "$here/claude-settings.json"
      --append-system-prompt "$(cat "$here/system-prompt.md")")

case "$mode" in
  new)    args+=(--session-id "$session_id") ;;
  resume) args+=(--resume "$session_id") ;;
  *) echo "unknown mode: $mode" >&2; exit 2 ;;
esac

exec claude "${args[@]}"
