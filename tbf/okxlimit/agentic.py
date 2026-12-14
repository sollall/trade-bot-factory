"""
OKX Agentic Wallet の指値 (venue = "agentic")。OKX の CLI (onchainos) の `strategy create-limit` で、値段を決めた注文を OKX 側に預ける。

Intent 注文 (ふつうの [[orders]]) との違い:
- 注文は OKX 側に置かれ、値段が trigger に届いたら OKX がスワップを実行する。bot が止まっていても待ち続ける (期限は 7 日で固定)
- ウォレットは Agentic Wallet (onchainos にログインすると作られる専用のもの)。okxlimit.toml の wallet や OKXLIMIT_PRIVATE_KEY とは別で、
  売るトークンはそちらに入れておく。秘密鍵は bot には無く、ログインの情報は ONCHAINOS_HOME に保存される
- 「届いたら成り行きで買う」注文なので、約定の値段は trigger から slippage_percent ぶんまで悪くなりうる (指値ちょうどの保証は無い)
- trigger は米ドルの値段。max_price / min_price をそのまま渡すので、相手のトークンは米ドルのステーブルコインにする

bot がするのは、注文を 1 つ置くこと・結果を見ること・期限で切れたら置き直すこと。ログインが切れていたら置かずに待つ (人がログインし直す)。
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Optional

from tbf.okxlimit.order import (
    FILLED_STATE, R_FILLED, R_PENDING, R_UNSURE, STOPPED_STATE, SUBMITTED, WATCH, Engine, Look, OrderConfig, prices, to_raw,
)

#: onchainos の置き場所。環境変数 OKXLIMIT_ONCHAINOS_BIN で変えられる
BIN_ENV, DEFAULT_BIN = "OKXLIMIT_ONCHAINOS_BIN", "onchainos"
#: strategy の status (onchainos の strategy-cli-reference.md)
ST_EXPIRED, ST_CANCELLED, ST_FAILED, ST_COMPLETED, ST_SUSPENDED = -7, -2, -1, 1, 4
STATUS_TEXT = {
    -7: "期限切れ", -3: "取り消し中", -2: "取り消し済み", -1: "失敗", 0: "約定の処理中", 1: "約定", 2: "作成中", 3: "待機中", 4: "一時停止",
}
#: offset_percent の基準にする値段 (onchainos market price) が、自分で取った見積もりの値段とこの割合 (%) より離れていたら置かない。
#: 置く値段は相場から offset_percent しか離さないので、基準がずれていると「届いている」扱いですぐ成り行きになる
PRICE_CHECK_PERCENT = Decimal("0.5")
#: 置けなかったあと、次に試すまでの秒数 (ログイン切れなどで毎回叩かない)
RETRY_SEC = 300
#: 置いた注文の状態を見に行く間隔 (秒)
FOLLOW_SEC = 60


class OnchainosError(Exception):
    """onchainos がはっきり断った ({"ok": false})"""


class OnchainosUnclear(Exception):
    """onchainos の返事が読めない・時間切れ。頼んだことが通ったかどうか分からない"""


class Onchainos:
    """onchainos を 1 回ずつ起動して、返事の JSON ({"ok": true, "data": ...}) を読む"""

    def __init__(self, binary: Optional[str] = None, timeout_sec: float = 90.0) -> None:
        self.binary = binary or os.environ.get(BIN_ENV) or DEFAULT_BIN
        self.timeout_sec = timeout_sec

    async def _exec(self, args: list[str]) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(
            self.binary, *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), self.timeout_sec)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise OnchainosUnclear(f"onchainos {' '.join(args[:2])} が {self.timeout_sec:.0f} 秒で終わらない") from None
        return proc.returncode or 0, out.decode("utf-8", "replace")

    async def run(self, *args: str) -> Any:
        what = " ".join(args[:2])
        try:
            _, text = await self._exec(list(args))
        except FileNotFoundError:
            # 起動できていない = 何も送っていない
            raise OnchainosError(f"onchainos が見つからない ({self.binary})。入れるか、{BIN_ENV} で場所を教える") from None
        res = None
        for line in reversed(text.strip().splitlines()):
            try:
                res = json.loads(line)
                break
            except ValueError:
                continue
        if not isinstance(res, dict) or "ok" not in res:
            raise OnchainosUnclear(f"onchainos {what} の返事が読めない: {text.strip()[:200]!r}")
        if not res["ok"]:
            # 返事にウォレットの中身や鍵は入らないが、長い文は切る
            raise OnchainosError(f"onchainos {what}: {str(res.get('error') or res.get('errorCode') or res.get('data'))[:300]}")
        return res.get("data")

    async def logged_in(self) -> bool:
        return bool((await self.run("wallet", "status") or {}).get("loggedIn"))

    async def create_limit(self, cfg: OrderConfig, trigger: Optional[Decimal] = None) -> dict:
        return await self.run(*create_limit_args(cfg, trigger)) or {}

    async def price(self, chain: int, token: str) -> Decimal:
        """トークンの今の値段 (米ドル)。OKX が指値の判定に使うのと同じ出どころ"""
        data = await self.run("market", "price", "--chain", str(chain), "--address", token)
        item = data[0] if isinstance(data, list) and data else data
        try:
            price = Decimal(str(item["price"]))
        except Exception:  # noqa: BLE001
            raise OnchainosError(f"onchainos market price の返事に値段が無い: {str(data)[:200]}") from None
        if price <= 0:
            raise OnchainosError(f"onchainos market price の値段がおかしい ({price})")
        return price

    async def open_ids(self) -> set[str]:
        """まだ終わっていない注文の ID (待機中・作成中・処理中・一時停止・取り消し中)"""
        data = await self.run("strategy", "list", "--limit", "100") or {}
        return {str(o["orderId"]) for o in data.get("list") or [] if o.get("orderId")}

    async def order(self, order_id: str) -> dict:
        items = (await self.run("strategy", "list", "--order-id", order_id) or {}).get("list") or []
        if not items:
            raise OnchainosError(f"注文 {order_id} が見つからない")
        return items[0]

    async def cancel(self, order_id: str) -> dict:
        return await self.run("strategy", "cancel", "--order-id", order_id) or {}


def is_buy(cfg: OrderConfig) -> bool:
    return cfg.side == "buy" if cfg.offset_percent is not None else cfg.max_price is not None


def trigger_from(cfg: OrderConfig, market: Decimal) -> Decimal:
    """offset_percent の指値を置く値段。買いは相場の下、売りは相場の上。有効数字 8 桁に丸める (買いは切り捨て・売りは切り上げ = 相場から遠い側)"""
    from decimal import ROUND_CEILING, ROUND_FLOOR, Context

    buying = is_buy(cfg)
    raw = market * (1 + (-cfg.offset_percent if buying else cfg.offset_percent) / 100)
    return Context(prec=8, rounding=ROUND_FLOOR if buying else ROUND_CEILING).plus(raw)


def create_limit_args(cfg: OrderConfig, trigger: Optional[Decimal] = None) -> list[str]:
    """max_price は「買うトークンの値段がここまで下がったら買う」、min_price は「売るトークンの値段がここまで上がったら売る」。
    offset_percent の指値は、置く直前に決めた値段 (trigger) を渡す"""
    buying = is_buy(cfg)
    if trigger is None:
        trigger = cfg.max_price if buying else cfg.min_price
    if trigger is None:
        raise ValueError(f"{cfg.name}: 置く値段が決まっていない")
    return [
        "strategy", "create-limit",
        "--chain-id", str(cfg.chain),
        "--from-token", cfg.sell,
        "--to-token", cfg.buy,
        "--amount", f"{cfg.sell_amount.normalize():f}",
        "--direction", "buy" if buying else "sell",
        "--trigger-price", f"{trigger.normalize():f}",
        # 書かないと CLI の既定は 15%。必ず設定の値を渡す
        "--slippage", cfg.slippage_percent,
    ]


def _amount(token: Any) -> Optional[str]:
    return str(token.get("tokenAmount")) if isinstance(token, dict) and token.get("tokenAmount") is not None else None


@dataclass
class AgenticEngine(Engine):
    """signer の枠には Onchainos を入れる (None ならドライラン)。wallet は使わない (Agentic Wallet は onchainos が持つ)"""

    _follow_at: float = field(default=0.0, repr=False)

    async def _quote(self) -> tuple[dict, Look]:
        """ふつうのスワップの見積もり (署名データなし・ウォレット不要)。値段を見るだけで、注文には使わない"""
        c = self.cfg
        if self._sell_decimals is None:
            if c.sell_decimals is None:
                raise ValueError(f"{c.name}: venue = \"agentic\" の指値には sell_decimals を書く")
            self._sell_decimals = c.sell_decimals
        sell_raw = to_raw(c.sell_amount, self._sell_decimals)
        quote = await self.api.quote(c.chain, c.sell, c.buy, sell_raw)
        ft, tt = quote["fromToken"], quote["toToken"]
        if int(ft["decimal"]) != self._sell_decimals:
            raise ValueError(f"{c.name}: 売るトークンの桁数が合わない (設定 {self._sell_decimals} / OKX {ft['decimal']})")
        bd, quoted = int(tt["decimal"]), int(quote["toTokenAmount"])
        if c.offset_percent is None:
            need = c.min_receive_amount()
        else:
            # 置いたあとは置いた値段、置く前は「いま置くならここ」(見積もりの値段から offset_percent)
            trig = self.state.get("trigger")
            sell, got = c.sell_amount, Decimal(quoted) / (Decimal(10) ** bd)
            market = (sell / got if is_buy(c) else got / sell) if got else Decimal(0)
            trig = Decimal(str(trig)) if trig else (trigger_from(c, market) if market else Decimal(0))
            need = (sell / trig if is_buy(c) else sell * trig) if trig else Decimal(0)
        look = Look(
            sell_raw=sell_raw, signed_min_raw=quoted, quoted_raw=quoted, need_raw=to_raw(need, bd, round_up=True),
            sell_decimals=self._sell_decimals, buy_decimals=bd, sell_symbol=ft.get("tokenSymbol", "?"), buy_symbol=tt.get("tokenSymbol", "?"),
        )
        self.prev_look, self.last_look, self.last_quote_at = self.last_look, look, self.clock()
        return quote, look

    async def step(self) -> None:
        st = self.state
        if st["state"] == SUBMITTED:
            if self.signer is not None and self.clock() >= self._follow_at:
                self._follow_at = self.clock() + FOLLOW_SEC
                await self._follow_agentic(st)
        look = None
        if st["state"] == WATCH and self.cfg.offset_percent is not None:
            # offset_percent は、置く前に自分でも値段を取って、基準の値段と突き合わせる
            _, look = await self._quote()
        if st["state"] == WATCH:
            await self._place(st, look)
        if self.done:
            return
        # 見積もりは Grafana とログに値段を出すためだけ (固定の値段の注文には使わない)。取れなくても置いた注文には関係ない
        if look is None:
            _, look = await self._quote()
        if self.state["state"] == WATCH and self.signer is None:
            self.log(f"{self.cfg.name}: 待ち (本番なら Agentic Wallet に指値を置く。ドライランなので置かない)  {look.text()}")

    async def _place(self, st: dict, look: Optional[Look] = None) -> None:
        c, cli = self.cfg, self.signer
        if cli is None or self.clock() < st.get("rest_after", 0):
            return
        later = dict(state=WATCH, rest_after=self.clock() + RETRY_SEC)
        try:
            if not await cli.logged_in():
                self.store.put(c.name, **later)
                self.log(f"{c.name}: onchainos にログインしていない。指値は置かない。ログインし直す (docs/okxlimit.md)。{RETRY_SEC} 秒後にまた見る")
                return
            trigger = None
            if c.offset_percent is not None:
                token = c.buy if is_buy(c) else c.sell
                market = await cli.price(c.chain, token)
                mine = prices(c, look).quoted
                if mine is None or abs(market / mine - 1) * 100 > PRICE_CHECK_PERCENT:
                    self.store.put(c.name, **later)
                    self.log(f"{c.name}: 基準の値段 ({market:.8g}) が見積もりの値段 ({mine and f'{mine:.8g}'}) と {PRICE_CHECK_PERCENT}% より離れている。置かない。{RETRY_SEC} 秒後にまた見る")
                    return
                trigger = trigger_from(c, market)
            before = await cli.open_ids()
        except (OnchainosError, OnchainosUnclear) as e:
            # ここまでは読むだけ。注文は出ていない
            self.store.put(c.name, **later)
            self.log(f"{c.name}: 指値を置く前の確認ができない。{RETRY_SEC} 秒後にまた試す: {e}")
            return
        at = round(self.clock(), 3)
        price = float(trigger if trigger is not None else c.max_price if c.max_price is not None else c.min_price)
        keep = {} if trigger is None else {"trigger": str(trigger)}
        entry = dict(at=at, valid_to=int(at) + 7 * 86400, limit_price=price, signed_price=None, quoted_price=None)
        # ここから先で失敗すると、注文が置かれたかどうか分からない。先に「停止」と書いてから投げる (落ちても二重に置かない)
        self.store.put(c.name, state=STOPPED_STATE, reason="指値を置く途中で止まった。onchainos strategy list で確かめてから reset する")
        try:
            res = await cli.create_limit(c, trigger)
        except (OnchainosError, OnchainosUnclear) as e:
            # 断られたように見えても、置かれていることがありうる。終わっていない注文が増えていないかを見て決める
            try:
                new = await cli.open_ids() - before
            except (OnchainosError, OnchainosUnclear) as e2:
                self.store.record(c.name, uid="", result=R_UNSURE, **entry)
                self.log(f"{c.name}: 指値を置けたか分からない ({e} / 確認も失敗: {e2})。止める。onchainos strategy list で確かめてから reset する")
                return
            if not new:
                self.store.put(c.name, **later)
                self.log(f"{c.name}: 指値を置けなかった。{RETRY_SEC} 秒後にまた試す: {e}")
                return
            if len(new) > 1:
                self.store.record(c.name, uid="", result=R_UNSURE, **entry)
                self.log(f"{c.name}: 覚えのない注文が {len(new)} 件増えている ({', '.join(sorted(new))})。止める。確かめてから reset する")
                return
            res = {"orderId": new.pop()}
        if res.get("belowMinimum"):
            self.store.put(c.name, state=STOPPED_STATE, reason=f"額が小さすぎる (最低 {res.get('minFromAmount')} {res.get('fromSymbol')})")
            self.log(f"{c.name}: 額が小さすぎて置けない (最低 {res.get('minFromAmount')} {res.get('fromSymbol')})。止める")
            return
        uid = str(res.get("orderId") or "")
        if not uid:
            self.store.record(c.name, uid="", result=R_UNSURE, **entry)
            self.log(f"{c.name}: 注文の ID が返ってこなかった。止める。onchainos strategy list で確かめてから reset する")
            return
        self.store.record(c.name, uid=uid, result=R_PENDING, **entry)
        self.store.put(c.name, state=SUBMITTED, order_uid=uid, valid_to=entry["valid_to"], **keep)
        self._follow_at = self.clock() + FOLLOW_SEC
        self.log(f"{c.name}: Agentic Wallet に指値を置いた  {' '.join(create_limit_args(c, trigger)[2:])}  orderId {uid}")

    async def _follow_agentic(self, st: dict) -> None:
        c, uid = self.cfg, st["order_uid"]
        try:
            o = await self.signer.order(uid)
        except (OnchainosError, OnchainosUnclear) as e:
            # 注文は OKX 側で生きている。見られないだけ (ログイン切れなど)
            self.log(f"{c.name}: 置いた指値の状態を見られない (注文は OKX 側に残っている): {e}")
            return
        status = int(o.get("status", 3))
        text = STATUS_TEXT.get(status, f"不明な状態 {status}")
        now = round(self.clock(), 3)
        if status == ST_COMPLETED:
            sold, bought = _amount(o.get("fromToken")), _amount(o.get("toToken"))
            self.store.close(c.name, uid, result=R_FILLED, closed_at=now)
            self.store.put(c.name, state=FILLED_STATE, order_uid=uid, sold=sold, bought=bought)
            self.log(f"{c.name}: 約定  売り {sold} / 受取 {bought}  orderId {uid}")
        elif status == ST_EXPIRED:
            self.store.close(c.name, uid, result="expired", closed_at=now)
            self.store.put(c.name, state=WATCH)
            self.log(f"{c.name}: 指値が期限 (7 日) で切れた。置き直す  orderId {uid}")
        elif status in (ST_CANCELLED, ST_FAILED):
            # 人が取り消した・実行に失敗した。勝手に置き直さない
            self.store.close(c.name, uid, result="cancelled" if status == ST_CANCELLED else "failed", closed_at=now)
            self.store.put(c.name, state=STOPPED_STATE, order_uid=uid, reason=f"注文が{text}")
            self.log(f"{c.name}: 注文が{text}。止める (もう一度置くなら reset)  orderId {uid}")
        elif status == ST_SUSPENDED:
            self.log(f"{c.name}: 指値が一時停止している (残高やガス代の不足など)。onchainos strategy list --order-id {uid} で理由を見る")
