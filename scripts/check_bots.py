"""
bots/ の全 bot を読み込み、動かす前に分かる間違いを落とす (CI と手元で使う)。
  - bot の import / 定義
  - 価格の取得元 (実装があるか・届くか・その timeframe の足があるか)
  - live にした銘柄が本番発注に対応しているか
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tbf.market import MARKET_VENUES, UNREACHABLE_FROM_WORKERS, venue_timeframes  # noqa: E402
from tbf.registry import bot_ids, load_bot  # noqa: E402
from tbf.worker.brokers import LIVE_SUPPORTED  # noqa: E402


def live_errors(bot) -> list[str]:
    """本番発注に対応していない銘柄を live に出さない"""
    if "live" not in bot.deploy:
        return []
    return [
        f"bots/{bot.id}: {alias} ({inst}) は本番発注に未対応のため live にできません"
        for alias, inst in bot.instruments.items()
        if (inst.venue, inst.kind) not in LIVE_SUPPORTED
    ]


def price_errors(bot) -> list[str]:
    """本番で価格が取れない bot を通さない。

    これが無いと実行時に毎 tick「no price」で落ちるだけで、
    バックテストは手元から取れてしまうので気づけない (TRA-81)。見張るのは 3 つ:
      1. 取得元が tbf/market/ に実装されていること
      2. その取得元が「本番では使わない」と決めたものでないこと (tbf.market.UNREACHABLE_FROM_WORKERS)
      3. その取得元に bot の timeframe の足があること
    """
    errors = []
    for alias, inst in bot.instruments.items():
        venue = inst.price_venue
        if venue not in MARKET_VENUES:
            errors.append(
                f"bots/{bot.id}: {alias} ({inst}) の価格の取得元 {venue!r} が tbf/market/ にありません "
                f"(使えるのは {', '.join(MARKET_VENUES)})"
            )
            continue
        if venue in UNREACHABLE_FROM_WORKERS:
            errors.append(
                f"bots/{bot.id}: {alias} ({inst}) の価格の取得元 {venue!r} は地域・IP の制限で"
                f"届かないことがあるので使えません (docs/market-data.md)。price_source で別の取得元を指定してください"
            )
        tfs = venue_timeframes(venue)
        if tfs and bot.timeframe not in tfs:
            errors.append(
                f"bots/{bot.id}: {alias} ({inst}) の価格の取得元 {venue!r} に "
                f"{bot.timeframe} 足はありません (あるのは {', '.join(tfs)})"
            )
    return errors


def main() -> None:
    ids = bot_ids()
    errors = []
    for i in ids:
        try:
            bot = load_bot(i)
        except Exception as e:  # noqa: BLE001
            errors.append(f"bots/{i}: {type(e).__name__}: {e}")
            continue
        errors += price_errors(bot) + live_errors(bot)
    if errors:
        sys.exit("\n".join(errors))

    print(f"ok: {len(ids)} bot(s): {', '.join(ids) or '(none)'}")


if __name__ == "__main__":
    main()
