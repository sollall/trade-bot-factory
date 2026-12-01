"""
更新のあと、新しい版の tick が実際に完了したことを /healthz で確かめる (deploy/setup-bot-server.sh から呼ぶ)。
時間内に確認できなければ失敗 (呼び出し側が直前の版に戻す)。標準ライブラリだけで動く。
    python scripts/deploy_guard.py verify --url http://127.0.0.1:8787 --build <sha>
持ち高の取り残しのチェックは python -m tbf.server check がやる。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request


def fetch_health(url: str) -> tuple[int, dict]:
    req = urllib.request.Request(url.rstrip("/") + "/healthz", headers={"user-agent": "trade-bot-factory-deploy"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read())
        except ValueError:
            return e.code, {}


def verify(url: str, build: str, timeout: float, interval: float) -> int:
    deadline = time.time() + timeout
    last: dict = {}
    while time.time() < deadline:
        try:
            status, last = fetch_health(url)
        except (OSError, ValueError) as e:
            status, last = 0, {"error": str(e)}
        if status == 200 and last.get("build") == build and last.get("last_tick_build") == build:
            errors = last.get("last_tick_errors", 0)
            if errors:
                print(f"::warning::新しい版で {errors} 個の bot がエラーになっています (/api/events を確認してください)")
            print(f"ok: build {build[:12]} の cron が完了しました {json.dumps(last, ensure_ascii=False)}")
            return 0
        print(f"waiting... status={status} {json.dumps(last, ensure_ascii=False)}")
        time.sleep(interval)
    print(f"::error::{timeout:.0f} 秒以内に build {build[:12]} の cron 完了を確認できませんでした: {json.dumps(last, ensure_ascii=False)}")
    return 1


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("verify")
    v.add_argument("--url", required=True)
    v.add_argument("--build", required=True)
    v.add_argument("--timeout", type=float, default=300)
    v.add_argument("--interval", type=float, default=15)
    a = ap.parse_args()
    sys.exit(verify(a.url, a.build, a.timeout, a.interval))


if __name__ == "__main__":
    main()
