#!/bin/sh
# deploy/services/okxlimit.service から呼ばれる。
# 本当に注文するかは okxlimit.toml の mode で決まる (指値ごと。"live" だけが注文する。既定は "paper")。docs/okxlimit.md
PY=/opt/trade-bot-venv/bin/python
[ -x "$PY" ] || PY=/usr/bin/python3
exec "$PY" -m tbf.okxlimit run --config /opt/trade-bot-factory/okxlimit.toml
