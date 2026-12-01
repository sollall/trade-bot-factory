#!/bin/sh
# trade-bot@.service から呼ばれる: /bin/sh deploy/run-bot.sh <mode>
# 依存を入れた venv (deploy/setup-bot-server.sh が作る) の Python で起動する。
# venv がまだ無いサーバー (この仕組みが入る前に設置して、まだ新しいスクリプトで更新していない) では OS の Python で動く。
# exec なので PID は変わらない (systemd の停止・読み直しの合図がそのまま届く)。
PY=/opt/trade-bot-venv/bin/python
[ -x "$PY" ] || PY=/usr/bin/python3
exec "$PY" -m tbf.server run --mode "$1" --db "/var/lib/trade-bot-$1/bot.sqlite"
