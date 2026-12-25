#!/usr/bin/env bash
# VPS の更新成功後に実行。ダッシュボード JSON は Grafana 自身が定期的に読む。
set -euo pipefail
cd "$(dirname "$0")"
command -v docker >/dev/null || exit 0
compose=(docker compose -f docker-compose.vps.yml)
# Alloy (ログ送り) は、設定 1 ファイルを直接つないでいて差し替えに気づかないので、変わったときは起動し直す
if ! git diff --quiet "$1" "$2" -- alloy && [ -n "$("${compose[@]}" ps -q --status running alloy)" ]; then
  "${compose[@]}" restart --no-deps alloy || echo "warning: Alloy を起動し直せませんでした" >&2
fi
if git diff --quiet "$1" "$2" -- docker-compose.vps.yml; then
  git diff --quiet "$1" "$2" -- grafana/provisioning && exit 0
  action=(restart --no-deps grafana)
else
  action=(up -d --no-deps --force-recreate grafana)
fi
running="$("${compose[@]}" ps -q --status running grafana)"
[ -n "$running" ] || exit 0
"${compose[@]}" "${action[@]}"
