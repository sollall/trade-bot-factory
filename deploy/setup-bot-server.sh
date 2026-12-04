#!/usr/bin/env bash
# VPS (AWS の EC2 / Lightsail など。Ubuntu 24.04, 1 vCPU / 1GB 程度) で bot を動かす。初回の設置も更新もこれ。
#   sudo bash deploy/setup-bot-server.sh                      # paper だけ
#   sudo MODES="paper live" bash deploy/setup-bot-server.sh   # live も (docs/vps.md を読んでから)
#   sudo REF=<commit> bash deploy/setup-bot-server.sh         # 版を指定 (手動で戻すとき)
# MODES は一度指定するとサーバーが覚える (/etc/trade-bot/modes)。以後は省略しても同じものを更新する。
#   sudo AUTO_UPDATE=on bash deploy/setup-bot-server.sh       # main が進んだら自動で更新する (止めるときは off)
# 自動更新 (deploy/auto-update.sh) もこのスクリプトを呼ぶ。
# 更新のときは: 新しい版を取り込み → チェック → 再起動 → 新しい版の tick 完了を確認。だめなら直前の版に戻す。
# bots/ だけの変更なら、再起動の代わりに止めずに読み直す (systemctl reload)。
#   sudo RESTART=1 bash deploy/setup-bot-server.sh            # bots/ だけの変更でも再起動する
# 事前に: VPS 作成時に SSH 公開鍵を登録しておくこと (パスワードログインは無効化する)
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/sollall/trade-bot-factory.git}"
BRANCH="${BRANCH:-main}"
REF="${REF:-}"
MODES="${MODES:-$(cat /etc/trade-bot/modes 2>/dev/null || echo paper)}"
# 自動更新用: 1 なら OS まわり (パッケージ更新・SSH・ファイアウォール) を触らない
SKIP_SYSTEM="${SKIP_SYSTEM:-}"
# on / off: main を 5 分おきに見に行って自動で更新する (deploy/auto-update.sh)。省略なら今のまま
AUTO_UPDATE="${AUTO_UPDATE:-}"
# 自動更新が「この版は試さない」と覚えておく場所 (失敗した版・手動で版を指定したときの main の先頭)
SKIP_FILE=/var/lib/trade-bot-update/skip
ALLOW_UNMANAGED="${ALLOW_UNMANAGED:-}"
# 1 なら、bots/ だけの変更でも読み直しで済ませず再起動する
RESTART="${RESTART:-}"
APP_DIR=/opt/trade-bot-factory
RUN_USER=tradebot
# 依存 (requirements.txt) を入れる場所。コードと同じく root 所有で、bot からは書き換えられない
VENV=/opt/trade-bot-venv

if [ "$(id -u)" -ne 0 ]; then echo "run as root"; exit 1; fi
for m in $MODES; do
  case "$m" in paper|live) ;; *) echo "MODES は paper / live だけです: $m"; exit 1 ;; esac
done
case "$AUTO_UPDATE" in ""|on|off) ;; *) echo "AUTO_UPDATE は on / off です"; exit 1 ;; esac
if [ ! -s /root/.ssh/authorized_keys ] && ! ls /home/*/.ssh/authorized_keys >/dev/null 2>&1; then
  echo "SSH 公開鍵が登録されていません。パスワードログインを無効化すると締め出されるので中止します"; exit 1
fi

port_of() { [ "$1" = live ] && echo 8788 || echo 8787; }
env_port() { local p; p="$(grep -E '^PORT=' "/etc/trade-bot/$1.env" | tail -1 | cut -d= -f2 || true)"; echo "${p:-$(port_of "$1")}"; }
as_bot() { (cd "$APP_DIR" && sudo -u "$RUN_USER" "$VENV/bin/python" "$@"); }

# requirements.txt (uv.lock から書き出した、版とハッシュを固定した一覧) を venv に入れる。
# 中身が前回と同じなら何もしない。ハッシュが合わないパッケージは入らない (--require-hashes)。
# 一覧から消したパッケージは venv に残る (害は無い。きれいにしたければ $VENV を消して実行し直す)。
# `if ! sync_deps` の中では set -e が効かないので、失敗は自分で返す
sync_deps() {
  local req="$APP_DIR/requirements.txt" stamp="$VENV/.requirements.sha256" sum
  if [ ! -x "$VENV/bin/python" ]; then
    python3 -c 'import ensurepip' 2>/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -y python3-venv || return 1
    python3 -m venv "$VENV" || return 1
  fi
  [ -f "$req" ] || return 0
  sum="$(sha256sum "$req" | cut -d' ' -f1)"
  [ "$sum" != "$(cat "$stamp" 2>/dev/null || true)" ] || return 0
  # コメントだけ (依存なし) なら pip は呼ばない
  if grep -qvE '^[[:space:]]*(#|$)' "$req"; then
    "$VENV/bin/pip" install --quiet --disable-pip-version-check --require-hashes -r "$req" || return 1
  fi
  echo "$sum" > "$stamp"
}

if [ -z "$SKIP_SYSTEM" ]; then
echo "== パッケージ更新と自動セキュリティ更新"
apt-get update -y
DEBIAN_FRONTEND=noninteractive apt-get upgrade -y
DEBIAN_FRONTEND=noninteractive apt-get install -y git python3 curl ufw unattended-upgrades fail2ban
dpkg-reconfigure -f noninteractive unattended-upgrades
python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' || { echo "Python 3.12 以上が必要です (Ubuntu 24.04 を使ってください)"; exit 1; }

echo "== SSH: 鍵認証のみ・パスワード禁止"
cat > /etc/ssh/sshd_config.d/90-hardening.conf <<'CONF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin prohibit-password
X11Forwarding no
MaxAuthTries 3
CONF
systemctl reload ssh || systemctl reload sshd

echo "== ファイアウォール: 外からは SSH のみ (ダッシュボードは SSH トンネルで見る)"
ufw default deny incoming
ufw default allow outgoing
ufw allow OpenSSH
ufw --force enable
fi

echo "== 実行ユーザー (ログイン不可) とコード"
id "$RUN_USER" >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin "$RUN_USER"
PREV=""
if [ -d "$APP_DIR/.git" ]; then
  PREV="$(git -C "$APP_DIR" rev-parse HEAD)"
  git -C "$APP_DIR" fetch origin "$BRANCH"
else
  git clone --branch "$BRANCH" "$REPO_URL" "$APP_DIR"
fi
git -C "$APP_DIR" checkout -q --detach "${REF:-origin/$BRANCH}"
NEW="$(git -C "$APP_DIR" rev-parse HEAD)"
# コードは root 所有 (bot から書き換えられないように)。Grafana 用の秘密のファイルはコンテナの中のユーザーが
# 読むので、持ち主を変えない (deploy/monitoring/, docs/vps.md)
find "$APP_DIR" \( -path "$APP_DIR/deploy/monitoring/secrets" -o -path "$APP_DIR/deploy/monitoring/prometheus/secrets" \) -prune \
  -o -exec chown -h root:root {} +
chmod -R go-w "$APP_DIR"

# 自動更新に「この版は試さない」と伝える。main が次に進めば、また自動で更新される
install -d -m 0755 "$(dirname "$SKIP_FILE")"
skip_version() { echo "$1" > "$SKIP_FILE"; }

restore_prev() {
  if [ -n "$PREV" ] && [ "$PREV" != "$NEW" ]; then
    git -C "$APP_DIR" checkout -q --detach "$PREV"
    echo "コードを直前の版 ${PREV:0:12} に戻しました"
    # 依存も直前の版のものに揃える
    sync_deps || echo "直前の版の依存を入れ直せませんでした (venv は新しい版のまま)"
  fi
}

echo "== 依存 (requirements.txt → $VENV)"
if ! sync_deps; then
  restore_prev
  skip_version "$NEW"
  echo "依存を入れられなかったので中止します (動いているものはそのまま)"; exit 1
fi

echo "== 環境変数ファイル"
install -d -m 0700 -o root -g root /etc/trade-bot
echo "$MODES" > /etc/trade-bot/modes
for m in $MODES; do
  f="/etc/trade-bot/$m.env"
  if [ ! -f "$f" ]; then
    {
      echo "PORT=$(port_of "$m")"
      echo "# 通知の先頭に付く名前"
      echo "INSTANCE=aws-$m"
      echo "# ADMIN_TOKEN=          # ダッシュボード / API の認証トークン"
      echo "# WEBHOOK_URL=          # Discord / Slack Incoming Webhook"
      echo "# HEARTBEAT_URL=        # tick が終わるたびに GET する URL (死活監視)"
      if [ "$m" = live ]; then
        echo "# BINANCE_API_KEY=      # 出金権限なし・この VPS の固定 IP に制限する"
        echo "# BINANCE_API_SECRET="
      fi
    } > "$f"
  fi
  chown root:root "$f"; chmod 0600 "$f"
done

echo "== チェック (bot の読み込み・持ち高の取り残し)"
for m in $MODES; do
  if ! as_bot -m tbf.server check --mode "$m" --db "/var/lib/trade-bot-$m/bot.sqlite" --allow "$ALLOW_UNMANAGED"; then
    restore_prev
    skip_version "$NEW"
    echo "[$m] チェックに失敗したので中止します (動いているものはそのまま)"; exit 1
  fi
done

echo "== systemd"
UNIT=/etc/systemd/system/trade-bot@.service
# 読み直し (reload) で済ませるのは、次を全部満たすときだけ。それ以外は今まで通り再起動する:
#   - 直前の版から、サーバーで動くもののうち bots/ しか変わっていない (tbf/ などは読み直しでは変わらない)
#   - 動いているプロセスが SIGHUP を知っている。知らない版は SIGHUP で落ちるので、「今回入れる前の unit に
#     ExecReload があったか」で見分ける
#   - RESTART=1 が指定されていない
# mode ごとの条件 (動いているか・動いている版が直前の版か) は下の can_reload で見る
BOTS_ONLY=""
if [ -z "$RESTART" ] && [ -n "$PREV" ] && [ "$PREV" != "$NEW" ] \
  && grep -q '^ExecReload=' "$UNIT" 2>/dev/null \
  && git -C "$APP_DIR" diff --quiet "$PREV" "$NEW" -- . ':(exclude)bots' ':(exclude,glob)**/*.md' ':(exclude).claude' ':(exclude).github' ':(exclude)docs'; then
  BOTS_ONLY=1
fi
can_reload() {
  [ -n "$BOTS_ONLY" ] || return 1
  systemctl is-active --quiet "trade-bot@$1" || return 1
  # 動いているプロセスが本当に直前の版か (/healthz の build)。前回の更新が途中で止まった等で古い版のまま
  # 動いていたら、読み直しでは tbf/ が古いまま残るので再起動する。確かめられないときも再起動
  local h
  h="$(curl -s -m 5 "http://127.0.0.1:$(env_port "$1")/healthz" || true)"
  case "$h" in *"\"build\": \"$PREV\""*) return 0 ;; esac
  return 1
}
install -m 0644 "$APP_DIR/deploy/trade-bot@.service" /etc/systemd/system/trade-bot@.service
systemctl daemon-reload
FAILED=""
for m in $MODES; do
  systemctl enable "trade-bot@$m" >/dev/null
  if can_reload "$m"; then
    echo "[$m] bots/ だけの変更なので、止めずに読み直します (reload)"
    systemctl reload "trade-bot@$m" || { echo "[$m] reload に失敗したので再起動します"; systemctl restart "trade-bot@$m"; }
  else
    echo "[$m] 再起動します (restart)"
    systemctl restart "trade-bot@$m"
  fi
  echo "[$m] 新しい版 ${NEW:0:12} の tick 完了を待ちます (最大 3 分)"
  if ! as_bot scripts/deploy_guard.py verify --url "http://127.0.0.1:$(env_port "$m")" --build "$NEW" --timeout 180 --interval 10; then
    FAILED="$m"; break
  fi
done

if [ -n "$FAILED" ]; then
  skip_version "$NEW"
  echo "[$FAILED] 新しい版の動作を確認できませんでした: journalctl -u trade-bot@$FAILED -n 100"
  if [ -n "$PREV" ] && [ "$PREV" != "$NEW" ]; then
    restore_prev
    install -m 0644 "$APP_DIR/deploy/trade-bot@.service" /etc/systemd/system/trade-bot@.service
    systemctl daemon-reload
    # 読み直しに失敗していても、ここは必ず再起動 (プロセスの中身を直前の版に揃える)
    for m in $MODES; do systemctl restart "trade-bot@$m"; done
    echo "直前の版で再起動しました (migration は追加だけなので DB はそのまま使えます)"
  fi
  exit 1
fi

# OKX DEX の指値 (tbf/okxlimit)。/etc/trade-bot/okxlimit.env を置いたサーバーでだけ動かす (docs/okxlimit.md)。
# bot とは独立なので、ここで失敗しても bot の更新は戻さない (警告だけ出す)
OKX_ENV=/etc/trade-bot/okxlimit.env
if [ -f "$OKX_ENV" ]; then
  echo "== okxlimit"
  chown root:root "$OKX_ENV"; chmod 0600 "$OKX_ENV"
  install -m 0644 "$APP_DIR/deploy/okxlimit.service" /etc/systemd/system/okxlimit.service
  systemctl daemon-reload
  systemctl enable okxlimit >/dev/null
  # 設定 (okxlimit.toml) が読めない版では入れ替えない (動いているものはそのまま)
  if as_bot -c 'from tbf.okxlimit.order import load_config; load_config("okxlimit.toml")'; then
    systemctl restart okxlimit
    sleep 5
    if systemctl is-active --quiet okxlimit; then
      echo "okxlimit: ${NEW:0:12} で動いています ($(grep -qE '^OKXLIMIT_SEND=1$' "$OKX_ENV" && echo '本当に注文する' || echo 'ドライラン'))"
    else
      echo "warning: okxlimit が起動しません: journalctl -u okxlimit -n 50"
    fi
  else
    echo "warning: okxlimit.toml が読めないので okxlimit は入れ替えません (動いていれば前の版のまま)"
  fi
elif [ -f /etc/systemd/system/okxlimit.service ]; then
  echo "== okxlimit: $OKX_ENV が無いので止めます"
  systemctl disable --now okxlimit 2>/dev/null || true
fi

if [ -n "$REF" ]; then
  # 版を指定したときは、自動更新がすぐ main の先頭に戻してしまわないようにする
  skip_version "$(git -C "$APP_DIR" rev-parse "origin/$BRANCH")"
else
  rm -f "$SKIP_FILE"
fi

if [ "$AUTO_UPDATE" = on ] || [ -f /etc/systemd/system/trade-bot-update.timer ]; then
  install -m 0644 "$APP_DIR/deploy/trade-bot-update.service" "$APP_DIR/deploy/trade-bot-update.timer" /etc/systemd/system/
  systemctl daemon-reload
fi
if [ "$AUTO_UPDATE" = on ]; then
  systemctl enable --now trade-bot-update.timer
  echo "自動更新を有効にしました (5 分おきに origin/$BRANCH を見ます)"
elif [ "$AUTO_UPDATE" = off ]; then
  systemctl disable --now trade-bot-update.timer 2>/dev/null || true
  echo "自動更新を止めました"
fi

cat <<MSG

完了: ${NEW:0:12} が動いています ($MODES)。
  状態:           systemctl status 'trade-bot@*'
  ログ:           journalctl -u trade-bot@paper -f   (指値: journalctl -u okxlimit -f)
  設定:           /etc/trade-bot/<mode>.env を編集して systemctl restart trade-bot@<mode>  (reload では反映されません)
  外への到達確認: cd $APP_DIR && sudo -u $RUN_USER $VENV/bin/python -m tbf.server check --mode paper --net
  ダッシュボード: 手元で ssh -L 8787:127.0.0.1:8787 <このサーバー> → http://localhost:8787/
  更新:           sudo bash $APP_DIR/deploy/setup-bot-server.sh
  自動更新:       sudo AUTO_UPDATE=on bash $APP_DIR/deploy/setup-bot-server.sh   (状態: systemctl list-timers trade-bot-update.timer)
MSG
