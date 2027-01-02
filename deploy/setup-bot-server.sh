#!/usr/bin/env bash
# VPS (AWS の EC2 / Lightsail など。Ubuntu 24.04, 1 vCPU / 1GB 程度) で bot を動かす。初回の設置も更新もこれ。
#   sudo bash deploy/setup-bot-server.sh                      # paper だけ
#   sudo MODES="paper live" bash deploy/setup-bot-server.sh   # live も (docs/vps.md を読んでから)
#   sudo REF=<commit> bash deploy/setup-bot-server.sh         # 版を指定 (手動で戻すとき)
# MODES は一度指定するとサーバーが覚える (/etc/trade-bot/modes)。以後は省略しても同じものを更新する。
#   sudo AUTO_UPDATE=on bash deploy/setup-bot-server.sh       # main が進んだら自動で更新する (止めるときは off)
#   sudo SIGNAL_FUNNEL=on bash deploy/setup-bot-server.sh     # 通知の受け口 (/api/signals) だけを Tailscale Funnel で外に出す (止めるときは off)
# 自動更新 (deploy/auto-update.sh) もこのスクリプトを呼ぶ。
# 更新のときは: 新しい版を取り込み → チェック → 再起動 → 新しい版の tick 完了を確認。だめなら直前の版に戻す。
# bots/ だけの変更なら、再起動の代わりに止めずに読み直す (systemctl reload)。
#   sudo RESTART=1 bash deploy/setup-bot-server.sh            # bots/ だけの変更でも再起動する
# bot のほかに、deploy/services/*.service (gap-paradex など常駐の道具) を全部入れて起動し、Grafana の見張り先も作り直す。
# なので「main に入れる」だけで、サーバーで起動して Grafana に出る (docs/vps.md の「常駐の道具」)。
#   sudo SERVICES_OFF="gap-paradex" bash deploy/setup-bot-server.sh   # このサーバーでは動かさない道具 (覚える。戻すときは SERVICES_OFF="")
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
# on / off: 通知の受け口 (POST /api/signals/<bot id>) だけを Tailscale Funnel でインターネットに出す。省略なら今のまま。
# 設定は Tailscale が覚えるので、指定するのは 1 回でよい。出すのは SIGNAL_FUNNEL_MODE (既定 paper) のサーバー
SIGNAL_FUNNEL="${SIGNAL_FUNNEL:-}"
SIGNAL_FUNNEL_MODE="${SIGNAL_FUNNEL_MODE:-paper}"
ALLOW_UNMANAGED="${ALLOW_UNMANAGED:-}"
# 1 なら、bots/ だけの変更でも読み直しで済ませず再起動する
RESTART="${RESTART:-}"
# このサーバーでは動かさない常駐の道具 (deploy/services/ の名前を空白区切り)。一度指定するとサーバーが覚える
SERVICES_OFF="${SERVICES_OFF-$(cat /etc/trade-bot/services.off 2>/dev/null || true)}"
APP_DIR=/opt/trade-bot-factory
RUN_USER=tradebot
# 依存 (requirements.txt) を入れる場所。コードと同じく root 所有で、bot からは書き換えられない
VENV=/opt/trade-bot-venv

if [ "$(id -u)" -ne 0 ]; then echo "run as root"; exit 1; fi
# 動かし始めた時点の自分の中身。コードを取り込んだあとで変わっていたら、新しい版のスクリプトで続ける (下)
SELF_SUM="$( { [ -f "$0" ] && sha256sum "$0" | cut -d' ' -f1; } || true)"
for m in $MODES; do
  case "$m" in paper|live) ;; *) echo "MODES は paper / live だけです: $m"; exit 1 ;; esac
done
case "$AUTO_UPDATE" in ""|on|off) ;; *) echo "AUTO_UPDATE は on / off です"; exit 1 ;; esac
case "$SIGNAL_FUNNEL" in ""|on|off) ;; *) echo "SIGNAL_FUNNEL は on / off です"; exit 1 ;; esac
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
if [ -n "${TBF_REEXEC:-}" ]; then
  # 新しい版のスクリプトで続けているところ (下)。コードはもう新しい版なので、直前の版と入れる版は引き継いだものを使う
  PREV="${TBF_PREV:-}"
elif [ -d "$APP_DIR/.git" ]; then
  PREV="$(git -C "$APP_DIR" rev-parse HEAD)"
  git -C "$APP_DIR" fetch origin "$BRANCH"
else
  git clone --branch "$BRANCH" "$REPO_URL" "$APP_DIR"
fi
git -C "$APP_DIR" checkout -q --detach "${TBF_REF:-${REF:-origin/$BRANCH}}"
NEW="$(git -C "$APP_DIR" rev-parse HEAD)"
# 設置の手順 (このスクリプト) が新しい版で変わっていたら、新しい版のもので最初からやり直す。
# こうしないと、手順の変更が効くのが「その次の更新」からになる (取り込む前の版のスクリプトが最後まで走るため)。
# OS まわりはもう済んでいるので飛ばす。やり直しは 1 回だけ
if [ -z "${TBF_REEXEC:-}" ] && [ -n "$SELF_SUM" ] \
  && [ "$(sha256sum "$APP_DIR/deploy/setup-bot-server.sh" | cut -d' ' -f1)" != "$SELF_SUM" ]; then
  echo "== 設置スクリプトが変わったので、新しい版 ${NEW:0:12} のもので続けます"
  export REPO_URL BRANCH REF MODES AUTO_UPDATE ALLOW_UNMANAGED RESTART SERVICES_OFF SIGNAL_FUNNEL SIGNAL_FUNNEL_MODE
  TBF_REEXEC=1 TBF_PREV="$PREV" TBF_REF="$NEW" SKIP_SYSTEM=1 exec bash "$APP_DIR/deploy/setup-bot-server.sh"
fi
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
echo "$SERVICES_OFF" > /etc/trade-bot/services.off
for m in $MODES; do
  f="/etc/trade-bot/$m.env"
  if [ ! -f "$f" ]; then
    {
      echo "PORT=$(port_of "$m")"
      echo "# 通知の先頭に付く名前"
      echo "INSTANCE=aws-$m"
      echo "# ADMIN_TOKEN=          # ダッシュボード / API の認証トークン"
      echo "# WEBHOOK_URL=          # Discord / Slack Incoming Webhook"
      echo "# SIGNAL_TOKEN=         # 外のアラートが POST /api/signals/<bot id> に付けるトークン (ADMIN_TOKEN とは別の値にする)"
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

# ---- 常駐の道具 (deploy/services/*.service。gap-paradex など) ----
# 置いてあるものは全部入れて起動する。足すのも外すのも main で決める (unit を足せば起動し、消せば止まる)。
# このサーバーでだけ動かしたくないものは SERVICES_OFF。鍵は /etc/trade-bot/<名前>.env (ひな形が無ければ置く)。
# bot とは独立なので、ここで失敗しても bot の更新は戻さない (警告だけ出す)
MON="$APP_DIR/deploy/monitoring"
TARGETS="$MON/prometheus/targets"
SVC_LIST=/etc/trade-bot/services
unit_header() { sed -n "s/^# $2:[[:space:]]*//p" "$1" | head -1; }
is_off() { case " $SERVICES_OFF " in *" $1 "*) return 0 ;; esac; return 1; }
write_target() { install -m 0644 /dev/null "$1"; printf '%s\n' "$2" > "$1"; }
install -d -m 0755 "$TARGETS" "$TARGETS/services"
rm -f "$TARGETS"/services/*.json
INSTALLED=""
KEEP=""      # 新しいほうがチェックに通らず、まだ止めてはいけない前の名前
REPLACED=""  # 新しいほうに入れ替えた前の名前
for unit in "$APP_DIR"/deploy/services/*.service; do
  [ -f "$unit" ] || continue
  name="$(basename "$unit" .service)"
  # 名前を変えた・分けた道具 (# tbf-replaces: <前の名前>) は、前の名前の SERVICES_OFF と鍵のファイルを引き継ぐ
  was="$(unit_header "$unit" tbf-replaces)"
  if is_off "$name" || { [ -n "$was" ] && is_off "$was"; }; then
    echo "== $name: このサーバーでは動かしません (SERVICES_OFF)"
    systemctl disable --now "$name" 2>/dev/null || true
    continue
  fi
  echo "== $name"
  INSTALLED="$INSTALLED $name"
  if [ -f "$APP_DIR/deploy/services/$name.env" ]; then
    if [ ! -f "/etc/trade-bot/$name.env" ]; then
      template="$APP_DIR/deploy/services/$name.env"
      if [ -n "$was" ] && [ -f "/etc/trade-bot/$was.env" ]; then template="/etc/trade-bot/$was.env"; fi
      install -m 0600 "$template" "/etc/trade-bot/$name.env"
      [ -z "$was" ] || sed -i "s/systemctl restart $was\$/systemctl restart $name/" "/etc/trade-bot/$name.env"
    fi
    chown root:root "/etc/trade-bot/$name.env"; chmod 0600 "/etc/trade-bot/$name.env"
  fi
  port="$(unit_header "$unit" tbf-metrics-port)"
  [ -z "$port" ] || write_target "$TARGETS/services/$name.json" "[{\"targets\": [\"127.0.0.1:$port\"], \"labels\": {\"service\": \"$name\"}}]"
  # 入れ替える前のチェック (設定が読めるか等) に通らない版では入れ替えない (動いていれば前の版のまま)
  precheck="$(unit_header "$unit" tbf-precheck)"
  # shellcheck disable=SC2086  # 引数として分けて渡す (unit の中に書くのは空白を含まない語だけ)
  if [ -n "$precheck" ] && ! as_bot $precheck; then
    echo "warning: $name のチェックに通らないので入れ替えません (動いていれば前の版のまま)"
    KEEP="$KEEP $was"
    continue
  fi
  install -m 0644 "$unit" "/etc/systemd/system/$name.service"
  systemctl daemon-reload
  systemctl enable "$name" >/dev/null
  REPLACED="$REPLACED $was"
  systemctl restart "$name" || true  # 1 つ起動できなくても、残りの道具は入れる (下で警告する)
  sleep 5
  if systemctl is-active --quiet "$name"; then
    echo "$name: ${NEW:0:12} で動いています"
  else
    echo "warning: $name が起動しません: journalctl -u $name -n 50"
  fi
done
# main から消えた道具は止めて外す (前回までにこのスクリプトが入れたものだけ)
for name in $(cat "$SVC_LIST" 2>/dev/null || true); do
  case " $INSTALLED " in *" $name "*) continue ;; esac
  [ -f "$APP_DIR/deploy/services/$name.service" ] && continue
  case " $REPLACED " in
    *" $name "*) ;;
    *) case " $KEEP " in *" $name "*) INSTALLED="$INSTALLED $name"; echo "== $name: 新しいほうを入れられなかったので、そのまま動かします"; continue ;; esac ;;
  esac
  echo "== $name: リポジトリから消えたので止めて外します"
  systemctl disable --now "$name" 2>/dev/null || true
  rm -f "/etc/systemd/system/$name.service"
  systemctl daemon-reload
done
echo "$INSTALLED" > "$SVC_LIST"

# ---- 監視 (Prometheus / Grafana。deploy/monitoring/) ----
# Prometheus の見張り先は、このサーバーで実際に動かしているものから毎回作り直す (targets/ は git に入れない)。
# Prometheus はこのファイルの変更を自分で拾う。なので bot も道具も、動き始めれば Grafana に出る。
# Grafana をまだ置いていないサーバーでは、ファイルができるだけで何も起きない (置き方は docs/vps.md)
echo "== 監視の見張り先"
install -d -m 0755 "$MON/prometheus/secrets"
for m in paper live; do
  tok="$MON/prometheus/secrets/${m}_token"
  case " $MODES " in
    *" $m "*)
      write_target "$TARGETS/trade-bot-$m.json" "[{\"targets\": [\"127.0.0.1:$(env_port "$m")\"]}]"
      # bot の /metrics を読むトークンは、bot の設定 (ADMIN_TOKEN) からそのまま写す。変えたら次の更新で追従する
      t="$(grep -E '^ADMIN_TOKEN=' "/etc/trade-bot/$m.env" | tail -1 | cut -d= -f2- | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'\$/\1/" || true)"
      if [ -n "$t" ]; then
        install -m 0600 -o 65534 -g 65534 /dev/null "$tok.tmp"
        printf '%s' "$t" > "$tok.tmp"
        mv -f "$tok.tmp" "$tok"
      fi
      ;;
    *) write_target "$TARGETS/trade-bot-$m.json" "[]" ;;
  esac
  # 動かしていない mode でも、ファイルが無いと Prometheus が設定を読めないことがあるので、空のものを置いておく
  [ -f "$tok" ] || install -m 0600 -o 65534 -g 65534 /dev/null "$tok"
done
unset t
# アラートや設定 (prometheus/*.yml) の変更は、Prometheus に合図を送って読み直させる (止めない)。
# ダッシュボード (grafana/dashboards/) は Grafana が自分で読み直す
if command -v docker >/dev/null 2>&1 \
  && [ -n "$(docker compose -f "$MON/docker-compose.vps.yml" ps -q prometheus 2>/dev/null || true)" ]; then
  if docker compose -f "$MON/docker-compose.vps.yml" kill -s SIGHUP prometheus >/dev/null 2>&1; then
    echo "Prometheus に設定を読み直させました"
  else
    echo "warning: Prometheus に合図を送れませんでした: cd $MON && docker compose -f docker-compose.vps.yml restart prometheus"
  fi
fi

if [ -n "$PREV" ] && [ "$PREV" != "$NEW" ]; then
  bash "$MON/reload-grafana.sh" "$PREV" "$NEW" || echo "警告: Grafana の更新に失敗しました" >&2
fi

if [ -n "$REF" ]; then
  # 版を指定したときは、自動更新がすぐ main の先頭に戻してしまわないようにする
  skip_version "$(git -C "$APP_DIR" rev-parse "origin/$BRANCH")"
else
  rm -f "$SKIP_FILE"
fi
# 「この版の設置を、この版のスクリプトで最後までやった」印。自動更新は、版が同じでもこの印が違えばもう一度流す
# (この印を知らない古い版のスクリプトが新しい版を入れた直後に、新しい手順を一度通すため。deploy/auto-update.sh)
echo "$NEW" > "$(dirname "$SKIP_FILE")/applied"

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

# 通知の受け口を外に出す。失敗しても bot は動いたままにする (ここまでの更新は取り消さない)
# TradingView の Webhook は 443 番にしか送れないので 443 を使う。Funnel は「その番号で出しているもの全部」を
# 公開するので、443 にほかのもの (tailscale serve で出した Grafana など) があるときは出さない
signal_funnel_on() {
  local m="$SIGNAL_FUNNEL_MODE" f="/etc/trade-bot/$SIGNAL_FUNNEL_MODE.env" other
  command -v tailscale >/dev/null || { echo "tailscale が入っていません (docs/vps.md の「出先から見る」)"; return 1; }
  tailscale status >/dev/null 2>&1 || { echo "tailscale にログインしていません: sudo tailscale up"; return 1; }
  grep -qE '^SIGNAL_TOKEN=.{16,}' "$f" 2>/dev/null || {
    echo "$f に SIGNAL_TOKEN (16 文字以上) がありません。無いまま出すと誰でも通知を入れられるので中止します"
    echo "  例: echo \"SIGNAL_TOKEN=\$(openssl rand -hex 24)\" | sudo tee -a $f && sudo systemctl restart trade-bot@$m"
    return 1
  }
  other="$(tailscale serve status --json 2>/dev/null | python3 -c '
import json, sys
try:
    cfg = json.loads(sys.stdin.read().strip() or "{}") or {}
except ValueError:
    print("?"); sys.exit()
for host, web in (cfg.get("Web") or {}).items():
    if host.endswith(":443"):
        for path in (web.get("Handlers") or {}):
            if path.rstrip("/") != "/api/signals":
                print(path)
' || echo '?')"
  if [ -n "$other" ]; then
    echo "443 番にほかのものが出ています ($(echo $other))。このまま Funnel を有効にするとそれも公開されるので中止します"
    echo "  Grafana などは別の番号へ移してください: sudo tailscale serve reset && sudo tailscale serve --bg --https=8443 3000"
    return 1
  fi
  tailscale funnel --bg --https=443 --set-path /api/signals "http://127.0.0.1:$(env_port "$m")/api/signals" || return 1
  tailscale funnel status || true
  echo "通知の受け口を外に出しました ([$m])。TradingView の Webhook URL:"
  echo "  https://<上に出た名前>/api/signals/<bot id>?token=<$f の SIGNAL_TOKEN>"
}
if [ "$SIGNAL_FUNNEL" = on ]; then
  signal_funnel_on || echo "通知の受け口は外に出していません (bot は動いています)。直してからもう一度 SIGNAL_FUNNEL=on で実行してください"
elif [ "$SIGNAL_FUNNEL" = off ]; then
  tailscale funnel --https=443 --set-path /api/signals off || true
  echo "通知の受け口を外に出すのを止めました (確認: tailscale funnel status)"
fi

cat <<MSG

完了: ${NEW:0:12} が動いています ($MODES)。
  状態:           systemctl status 'trade-bot@*'$(for n in $INSTALLED; do printf ' %s' "$n"; done)
  ログ:           journalctl -u trade-bot@paper -f   (道具: journalctl -u <名前> -f)
  設定:           /etc/trade-bot/<mode>.env を編集して systemctl restart trade-bot@<mode>  (reload では反映されません)
  外への到達確認: cd $APP_DIR && sudo -u $RUN_USER $VENV/bin/python -m tbf.server check --mode paper --net
  ダッシュボード: 手元で ssh -L 8787:127.0.0.1:8787 <このサーバー> → http://localhost:8787/
  更新:           sudo bash $APP_DIR/deploy/setup-bot-server.sh
  通知を外から:   sudo SIGNAL_FUNNEL=on bash $APP_DIR/deploy/setup-bot-server.sh   (TradingView などの Webhook 用。docs/vps.md)
  自動更新:       sudo AUTO_UPDATE=on bash $APP_DIR/deploy/setup-bot-server.sh   (状態: systemctl list-timers trade-bot-update.timer)
MSG
