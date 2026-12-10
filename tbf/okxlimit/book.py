"""
[[books]]: 1 秒のヒゲを拾う指値を、相場に付いて行かせながら両側に置きっぱなしにし、持ち高が偏ったら少しずつ解消する。

  買い  <name>-buy   quote を売って base を買う。相場より premium_percent 有利な値段に置きっぱなし。約定したらまた置く
  売り  <name>-sell  この道具が買った base だけを売る。ふだんは相場より premium_percent 有利な値段に置きっぱなし
  解消  持ち高 (quote 換算) が max_position を超えたら買いを止め、unwind_interval_sec ごとに unwind_slice ずつ
        今の値段で売る。unwind_to まで減ったら買いを再開する

注文そのもの (見積もり・署名の前の確認・出し直し・履歴) は order.py の Engine をそのまま使う。ここは「どちらを・幾ら・どの値段で」を
決めて、約定を帳簿に付けるだけ。帳簿は控えめに付ける: 買いは「最低でも受け取った量」、売りは「売った量」。
実際の残高は帳簿より多いことはあっても少ないことはない前提 (送金で目減りするトークンは別。docs/okxlimit.md)
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Callable, Optional

from tbf.okxlimit.client import OkxDex
from tbf.okxlimit.order import FILLED_STATE, MAX_EXPIRATION_SEC, PAPER, WATCH, Engine, OrderConfig, StateStore, from_raw, to_raw
from tbf.okxlimit.signer import Signer

SPIKE, UNWIND = "spike", "unwind"
#: 持ち高がこれ (1 回に買う額に対する割合) より小さければ、売りを出さない (端数)
DUST_RATIO = Decimal("0.01")


@dataclass(frozen=True)
class BookConfig:
    name: str
    chain: int
    base: str  # 拾うトークン (PAXG など)
    quote: str  # 払うトークン (USDC など)
    base_decimals: int
    quote_decimals: int
    # 1 回に買う額 (quote)。売りも 1 回にこの額ぶんまで
    quote_amount: Decimal
    # 相場よりこれ (%) だけ有利な値段に置く
    premium_percent: Decimal
    # 持ち高 (quote 換算) がこれを超えたら、買いを止めて解消を始める
    max_position: Decimal
    # 解消はここまで減らす。減ったら買いを再開する
    unwind_to: Decimal
    # 解消で 1 回に売る額 (quote 換算) と、その間隔
    unwind_slice: Decimal
    unwind_interval_sec: float = 600.0
    slippage_percent: str = "0.5"
    expiration_sec: int = 180
    settlement_contract: str = ""
    allow_commission: bool = False
    # "live" なら本当に注文する。"paper" (既定) は見るだけ (order.py の OrderConfig.mode と同じ)
    mode: str = PAPER

    @property
    def leg_names(self) -> tuple[str, str]:
        return f"{self.name}-buy", f"{self.name}-sell"

    def validate(self) -> None:
        n = self.name
        if not n or n.startswith("_"):
            raise ValueError(f"books の name は空や _ 始まりにしない ({n!r})")
        if self.base == self.quote:
            raise ValueError(f"{n}: base と quote が同じ")
        for key in ("quote_amount", "premium_percent", "max_position", "unwind_slice"):
            if getattr(self, key) <= 0:
                raise ValueError(f"{n}: {key} は正の数")
        if self.premium_percent >= 50:
            raise ValueError(f"{n}: premium_percent が大きすぎる (50 未満)")
        if not 0 <= self.unwind_to < self.max_position:
            raise ValueError(f"{n}: unwind_to は 0 以上で max_position より小さく")
        if self.unwind_interval_sec < 0:
            raise ValueError(f"{n}: unwind_interval_sec は 0 以上")
        if not 0 <= self.base_decimals <= 36 or not 0 <= self.quote_decimals <= 36:
            raise ValueError(f"{n}: base_decimals / quote_decimals がおかしい")
        for leg in (self.buy_leg(), self.sell_leg(Decimal(1), SPIKE)):
            leg.validate()

    def _leg(self, **over) -> OrderConfig:
        return OrderConfig(
            chain=self.chain,
            slippage_percent=self.slippage_percent,
            expiration_sec=self.expiration_sec,
            settlement_contract=self.settlement_contract,
            allow_commission=self.allow_commission,
            mode=self.mode,
            # 解消で「一瞬の下げ」と見なす大きさ。拾う大きさの半分
            jump_guard_percent=self.premium_percent / 2,
            **over,
        )

    def buy_leg(self) -> OrderConfig:
        return self._leg(
            name=self.leg_names[0], sell=self.quote, buy=self.base, sell_amount=self.quote_amount, sell_decimals=self.quote_decimals,
            premium_percent=self.premium_percent, resting=True,
        )

    def sell_leg(self, base_amount: Decimal, mode: str) -> OrderConfig:
        how = dict(at_market=True) if mode == UNWIND else dict(premium_percent=self.premium_percent, resting=True)
        return self._leg(
            name=self.leg_names[1], sell=self.base, buy=self.quote, sell_amount=base_amount, sell_decimals=self.base_decimals,
            price_per_sold=True, **how,
        )


def parse_books(raw: list[dict]) -> list[BookConfig]:
    out = []
    for b in raw:
        num = {k: Decimal(str(b[k])) for k in ("quote_amount", "premium_percent", "max_position", "unwind_slice")}
        bc = BookConfig(
            name=b["name"],
            chain=int(b["chain"]),
            base=b["base"].lower(),
            quote=b["quote"].lower(),
            base_decimals=int(b["base_decimals"]),
            quote_decimals=int(b["quote_decimals"]),
            unwind_to=Decimal(str(b["unwind_to"])) if "unwind_to" in b else num["max_position"] / 2,
            unwind_interval_sec=float(b.get("unwind_interval_sec", 600)),
            slippage_percent=str(b.get("slippage_percent", "0.5")),
            expiration_sec=int(b.get("expiration_sec", 180)),
            settlement_contract=b.get("settlement_contract", "").lower(),
            allow_commission=bool(b.get("allow_commission", False)),
            mode=str(b.get("mode", PAPER)),
            **num,
        )
        if not 1 <= bc.expiration_sec <= MAX_EXPIRATION_SEC:
            raise ValueError(f"{bc.name}: expiration_sec は 1〜{MAX_EXPIRATION_SEC}")
        bc.validate()
        out.append(bc)
    if len({b.name for b in out}) != len(out):
        raise ValueError("books の name は重ならないようにする")
    return out


class Book:
    def __init__(
        self, cfg: BookConfig, wallet: str, api: OkxDex, store: StateStore, signer: Optional[Signer],
        log: Callable[[str], None], clock: Callable[[], float],
    ) -> None:
        self.cfg, self.store, self.log, self.clock = cfg, store, log, clock
        self.buy = Engine(cfg.buy_leg(), wallet, api, store, signer, log, clock)
        self.sell = Engine(cfg.sell_leg(Decimal(1), SPIKE), wallet, api, store, signer, log, clock)
        self.errors = 0

    @property
    def engines(self) -> list[Engine]:
        return [self.buy, self.sell]

    # --- 帳簿 ---

    @property
    def ledger(self) -> dict:
        d = {
            "base_raw": 0, "spent_raw": 0, "got_raw": 0, "unwinding": False, "last_unwind_at": 0.0, "sell_mode": SPIKE,
            "counted": {}, "fills": {"buy": 0, SPIKE: 0, UNWIND: 0},
        }
        d.update(self.store.book(self.cfg.name))
        return d

    def _save(self, led: dict) -> None:
        self.store.put_book(self.cfg.name, **led)

    @property
    def base_raw(self) -> int:
        return int(self.ledger["base_raw"])

    def price(self) -> Optional[Decimal]:
        """base 1 枚の値段 (quote)。2 本の指値のうち、新しい方の見積もりから"""
        c, best = self.cfg, None
        for e, base_is_bought in ((self.buy, True), (self.sell, False)):
            look = e.last_look
            if look is None or not look.quoted_raw or not look.sell_raw:
                continue
            if best is not None and (e.last_quote_at or 0) <= best[0]:
                continue
            base_raw, quote_raw = (look.quoted_raw, look.sell_raw) if base_is_bought else (look.sell_raw, look.quoted_raw)
            best = (e.last_quote_at or 0, from_raw(quote_raw, c.quote_decimals) / from_raw(base_raw, c.base_decimals))
        return None if best is None else best[1]

    def value(self) -> Optional[Decimal]:
        """持ち高を quote に直したもの。値段がまだ無ければ None"""
        held = self.base_raw
        if held <= 0:
            return Decimal(0)
        p = self.price()
        return None if p is None else from_raw(held, self.cfg.base_decimals) * p

    def _harvest(self) -> None:
        """約定した指値を帳簿に付けて、見張りに戻す"""
        c = self.cfg
        for e, side in ((self.buy, "buy"), (self.sell, "sell")):
            st = e.state
            if st["state"] != FILLED_STATE:
                continue
            led = self.ledger
            uid = st.get("order_uid")
            # 帳簿を書いた直後に落ちても、同じ注文を二度数えない
            if led["counted"].get(side) != uid:
                sell_raw, min_raw = int(st.get("sell_raw") or 0), int(st.get("min_raw") or 0)
                if side == "buy":
                    led["base_raw"] = int(led["base_raw"]) + min_raw
                    led["spent_raw"] = int(led["spent_raw"]) + sell_raw
                    kind = "buy"
                else:
                    led["base_raw"] = max(0, int(led["base_raw"]) - sell_raw)
                    led["got_raw"] = int(led["got_raw"]) + min_raw
                    kind = led.get("sell_mode", SPIKE)
                led["fills"][kind] = int(led["fills"].get(kind, 0)) + 1
                led["counted"][side] = uid
                self._save(led)
                held = from_raw(led["base_raw"], c.base_decimals)
                what = {"buy": "買い", SPIKE: "売り", UNWIND: "解消"}[kind]
                self.log(f"{c.name}: 約定を帳簿に付けた ({what})。持ち高 {held.normalize():f}")
            self.store.put(e.cfg.name, state=WATCH)

    # --- 1 回ぶん ---

    async def step(self) -> None:
        c = self.cfg
        self._harvest()
        if self.price() is None:
            # 最初の 1 回は値段を取るだけ (注文は次の回から)
            try:
                await self.buy._quote()
            except Exception:
                # 買いの見積もりが取れなくても、出ている注文の結果は追う。持ち高があれば、売りの見積もりから値段を取る
                await self.buy.settle()
                if await self.sell.settle() and self.base_raw > 0:
                    self.sell.cfg = c.sell_leg(from_raw(self.base_raw, c.base_decimals), SPIKE)
                    await self.sell._quote()
                raise
            return
        value = self.value()
        led = self.ledger
        unwinding = bool(led["unwinding"])
        if value is not None:
            if value > c.max_position and not unwinding:
                unwinding = True
                self.log(f"{c.name}: 持ち高 {value:.6g} が上限 {c.max_position.normalize():f} を超えた。買いを止めて、少しずつ解消する")
            elif value <= c.unwind_to and unwinding:
                unwinding = False
                self.log(f"{c.name}: 持ち高が {value:.6g} まで減った。買いを再開する")
            if unwinding != bool(led["unwinding"]):
                led["unwinding"] = unwinding
                self._save(led)

        failed: Optional[Exception] = None
        try:
            # 出ている注文の結果は必ず見る。新しく買うのは、解消していないときだけ
            if await self.buy.settle() and not unwinding:
                await self.buy._watch()
        except Exception as ex:  # noqa: BLE001  買いが転んでも、売り (解消) は進める
            failed = ex
        await self._step_sell(unwinding)
        if failed is not None:
            raise failed

    async def _step_sell(self, unwinding: bool) -> None:
        c, e = self.cfg, self.sell
        # 切れた・約定しなかったら、同じ回のうちに決め直して出す (置きっぱなしの間を空けない)
        if not await e.settle():
            return
        held, price = self.base_raw, self.price()
        if held <= 0 or price is None or price <= 0:
            return
        if from_raw(held, c.base_decimals) * price < c.quote_amount * DUST_RATIO:
            return
        led = self.ledger
        due = unwinding and self.clock() - float(led["last_unwind_at"]) >= c.unwind_interval_sec
        mode = UNWIND if due else SPIKE
        want = to_raw((c.unwind_slice if due else c.quote_amount) / price, c.base_decimals)
        amount = min(held, max(1, want))
        # 残りが端数になるなら、まとめて売る
        if from_raw(held - amount, c.base_decimals) * price < c.quote_amount * DUST_RATIO:
            amount = held
        e.cfg = c.sell_leg(from_raw(amount, c.base_decimals), mode)
        if led.get("sell_mode") != mode:
            led["sell_mode"] = mode
            self._save(led)
        try:
            await e._watch()
        finally:
            if due and e.state["state"] != WATCH:
                # 出した (か、出たか分からない)。次の 1 回は間隔を空けてから
                led = self.ledger
                led["last_unwind_at"] = self.clock()
                self._save(led)

    def snapshot(self) -> dict:
        """Grafana とログ用"""
        c, led = self.cfg, self.ledger
        price, value = self.price(), self.value()
        spent, got = from_raw(led["spent_raw"], c.quote_decimals), from_raw(led["got_raw"], c.quote_decimals)
        return {
            "base": from_raw(led["base_raw"], c.base_decimals),
            "price": price,
            "value": value,
            "spent": spent,
            "got": got,
            # 売って受け取った額 - 買いに払った額 + 残りの持ち高の今の値打ち
            "pnl": None if value is None else got - spent + value,
            "unwinding": bool(led["unwinding"]),
            "fills": dict(led["fills"]),
        }
