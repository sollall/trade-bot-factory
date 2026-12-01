#!/usr/bin/env bash
# main が進んでいたら bot を更新する。trade-bot-update.timer が 5 分おきに root で動かす
# (有効にするのは: sudo AUTO_UPDATE=on bash deploy/setup-bot-server.sh)。
# このサーバーから GitHub を見に行くだけなので、外から入る口も GitHub に置く鍵も要らない。
#   - 更新そのものは setup-bot-server.sh (チェック → 再起動 → tick 完了の確認 → だめなら直前の版に戻す)。
#     bots/ だけの変更なら、再起動の代わりに止めずに読み直す (どちらにするかは setup-bot-server.sh が決める)
#   - 失敗した版は二度試さない。main が次に進んだら、また試す
#   - 文書だけの変更では何もしない
set -euo pipefail

BRANCH="${BRANCH:-main}"
APP_DIR=/opt/trade-bot-factory
SKIP_FILE=/var/lib/trade-bot-update/skip

# 同時に 2 つは走らせない
exec 9>/run/trade-bot-update.lock
flock -n 9 || exit 0

git -C "$APP_DIR" fetch -q origin "$BRANCH"
CUR="$(git -C "$APP_DIR" rev-parse HEAD)"
NEW="$(git -C "$APP_DIR" rev-parse "origin/$BRANCH")"
[ "$NEW" != "$CUR" ] || exit 0
[ "$NEW" != "$(cat "$SKIP_FILE" 2>/dev/null || true)" ] || exit 0
# サーバーで動くものに関係しない変更だけなら何もしない (次に関係する変更が来たときにまとめて入る)
if git -C "$APP_DIR" diff --quiet "$CUR" "$NEW" -- . ':(exclude,glob)**/*.md' ':(exclude).claude' ':(exclude).github' ':(exclude)docs'; then
  exit 0
fi

notify() {
  # 通知先は bot と同じ WEBHOOK_URL (live を優先)
  local url
  url="$(grep -hE '^WEBHOOK_URL=' /etc/trade-bot/live.env /etc/trade-bot/paper.env 2>/dev/null | head -1 | cut -d= -f2- || true)"
  [ -n "$url" ] || return 0
  curl -fsS -m 15 -H 'content-type: application/json' \
    -d "{\"content\": \"$1\", \"text\": \"$1\"}" "$url" >/dev/null || echo "notify failed"
}

echo "更新します: ${CUR:0:12} -> ${NEW:0:12}"
if REF="$NEW" SKIP_SYSTEM=1 AUTO_UPDATE="" bash "$APP_DIR/deploy/setup-bot-server.sh"; then
  # setup-bot-server.sh は REF 付きだと「手動で版を指定した」とみなして自動更新を保留にするので、解く
  rm -f "$SKIP_FILE"
  notify "[$(hostname)] :rocket: bot を ${NEW:0:12} に更新しました"
else
  echo "$NEW" > "$SKIP_FILE"
  notify "[$(hostname)] :rotating_light: ${NEW:0:12} への自動更新に失敗しました。直前の版で動いています (journalctl -u trade-bot-update -n 100)。main が次に進むまで再試行しません"
  exit 1
fi
