"""
値段が動いた瞬間に指値を逃がすための、速い値段 (docs/dexgap.md の「速い置き直し」)。

- Hyperliquid の最良気配 (bbo): 動くたびに届く。指値の基準
- Binance の板 (depth5、0.1 秒ごと): Hyperliquid より約 0.6 秒早く動く。売買には使わず、口座も鍵も要らない公開の値段を読むだけ。
  値段そのものは使わず、直前 LEAD_MS の動きの割合だけを「Hyperliquid にまだ出ていない動き」とみなす
Binance に無い銘柄・受信が止まっている間は、Hyperliquid だけで動く
"""

from __future__ import annotations

import asyncio
import json
from collections import deque

from tbf.pdxgap.feeds import BN_REST, BN_WS_BOOK, BnConn, FeedFatal, _log, bn_stream_symbol

LEAD_MS = 700            # Binance が先に動く時間 (2027-01-02 に 8 銘柄・1 分の測定で 550〜700ms)
LEAD_ALIVE_MS = 3000     # Binance から何も来ない時間がこれを超えたら使わない
BBO_QUIET_MS = 1000      # bbo がこれだけ来なければ、l2Book の仲値を使う
PRICE_TOLERANCE = 0.05   # Binance と値段 (倍率を除く) がこれ以上違う組は別物とみなす
RETRY_SEC = 60


class FastPrices:
    def __init__(self) -> None:
        self.hl: dict[str, tuple[int, float]] = {}
        self._bn: dict[str, deque] = {}
        self.bn_seen = 0             # Binance から最後に何か届いた時刻
        self.bn_markets = 0          # Binance に対応がある銘柄の数

    def set_bbo(self, m: str, t: int, mid: float) -> None:
        self.hl[m] = (t, mid)

    def set_book(self, m: str, t: int, mid: float) -> None:
        x = self.hl.get(m)
        if x is None or t - x[0] >= BBO_QUIET_MS:
            self.hl[m] = (t, mid)

    def add_bn(self, m: str, t: int, mid: float) -> None:
        self.bn_seen = t
        dq = self._bn.setdefault(m, deque())
        dq.append((t, mid))
        while len(dq) > 1 and dq[1][0] <= t - LEAD_MS:
            dq.popleft()

    def lead(self, m: str, now: int) -> float:
        """Binance の直前の動き (1.0 = 動いていない)"""
        dq = self._bn.get(m)
        if not dq or now - self.bn_seen > LEAD_ALIVE_MS:
            return 1.0
        # 動きが無ければ届かないので、LEAD_MS より前の最後の値を「そのときの値段」とする
        past = None
        for t, px in dq:
            if t > now - LEAD_MS:
                break
            past = px
        return dq[-1][1] / past if past else 1.0


def bn_symbols(markets: dict[str, float], info: list[dict], prices: dict[str, float], alias: dict[str, str]) -> dict[str, str]:
    """Hyperliquid の coin → Binance の銘柄。markets は coin ごとのマーク。名前と値段 (1000 倍などの倍率は除く) の両方が合うものだけ"""
    by = {
        x["baseAsset"]: x["symbol"] for x in info
        if x.get("quoteAsset") == "USDT" and x.get("status") == "TRADING" and x.get("contractType") in ("PERPETUAL", "TRADIFI_PERPETUAL")
    }
    back: dict[str, list[str]] = {}
    for k, v in alias.items():
        back.setdefault(v, []).append(k)
    out = {}
    for coin, mark in markets.items():
        name = coin.split(":")[-1]
        core = name[1:] if ":" not in coin and name[0] == "k" and name[1:2].isupper() else name
        names = [name, *back.get(name, [])] if ":" in coin else [core, "1000" + core, "1000000" + core, "1M" + core]
        for n in names:
            px = prices.get(by.get(n, ""))
            if px and mark and any(abs(px * mult / mark - 1) < PRICE_TOLERANCE for mult in (1, 1000, 1e-3, 1e-6)):
                out[coin] = by[n]
                break
    return out


async def run_lead(rest, eng, alias: dict[str, str], stop: asyncio.Event) -> None:
    """Binance の値段を受け続ける。取れなくても bot は止めない (Hyperliquid だけで動く)。売買の側の例外だけは外に出す"""
    while not stop.is_set():
        try:
            marks = {m: float(p.get("markPrice") or 0) for m in eng.markets if (p := eng.md.bn_premium.get(m))}
            info = await rest.bn_exchange_info()
            prices = {x["symbol"]: float(x["markPrice"]) for x in await rest._get(rest.bn, BN_REST + "premiumIndex")}
            symbols = bn_symbols(marks, info, prices, alias)
            eng.fast.bn_markets = len(symbols)
            none = sorted(set(eng.markets) - set(symbols))
            _log(f"先読みの Binance: {len(symbols)} / {len(eng.markets)} 銘柄 (残りは Hyperliquid だけで逃げる: {' '.join(none) or 'なし'})")
            coins = {s: m for m, s in symbols.items()}

            def on_text(t: int, raw: str) -> None:
                m = coins.get(bn_stream_symbol(raw) or "")
                if m is None:
                    return
                try:
                    d = json.loads(raw)["data"]
                    bid, ask = float(d["b"][0][0]), float(d["a"][0][0])
                except (ValueError, KeyError, IndexError, TypeError):
                    conn.status.decode_errors += 1
                    return
                if 0 < bid < ask:
                    eng.on_lead(m, t, (bid + ask) / 2)

            conn = BnConn("lead_binance", BN_WS_BOOK, "depth5@100ms", sorted(coins), on_text)
            eng.lead_status = conn.status
            await conn.run(stop)
        except FeedFatal as e:
            if e.__cause__ is not None:
                raise          # 売買の側の例外。隠さない
            _log(f"先読みの Binance: {e}。{RETRY_SEC} 秒後にやり直す")
        except Exception as e:  # noqa: BLE001
            _log(f"先読みの Binance が使えない (Hyperliquid だけで動かす): {type(e).__name__}: {e}")
        try:
            await asyncio.wait_for(stop.wait(), RETRY_SEC)
        except asyncio.TimeoutError:
            pass
