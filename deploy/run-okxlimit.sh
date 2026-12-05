#!/bin/sh
# deploy/services/okxlimit.service から呼ばれる。/etc/trade-bot/okxlimit.env に OKXLIMIT_SEND=1 があるときだけ本当に注文する。
# 無ければドライラン (見張ってログを出すだけ)。本当に注文するかは、サーバーの上で人間が決める (docs/okxlimit.md)
PY=/opt/trade-bot-venv/bin/python
[ -x "$PY" ] || PY=/usr/bin/python3
if [ "${OKXLIMIT_SEND:-}" = 1 ]; then
  exec "$PY" -m tbf.okxlimit run --config /opt/trade-bot-factory/okxlimit.toml --send
fi
exec "$PY" -m tbf.okxlimit run --config /opt/trade-bot-factory/okxlimit.toml
