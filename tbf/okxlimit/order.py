"""
指値の本体。OKX の Intent 注文は長くても 300 秒で切れるので、板に置きっぱなしにはできない。
代わりに見積もりを見張り、「署名する最低受取量」が指値を満たしたときだけ注文を出す。

  WATCH --(最低受取量 >= 指値)--> SUBMITTED --(約定)--> FILLED  (終わり。二度と出さない)
     ^                               |
     +---(期限切れ・約定せず)--------+        残高か承認が足りない・取り消し --> STOPPED (人が見る)

注文を出せたか分からないとき (通信エラー) は、その署名が切れる時刻まで UNSURE で待つ。二重に買わないため
"""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Callable, Optional

from tbf.okxlimit.client import FILLED, PENDING, RETRYABLE, STATUS_TEXT, OkxDex, OkxError
from tbf.okxlimit.signer import Signer

WATCH, SUBMITTED, UNSURE, FILLED_STATE, STOPPED_STATE = "watch", "submitted", "unsure", "filled", "stopped"
#: OKX の上限 (見積もりの expiration は最大 300 秒)
MAX_EXPIRATION_SEC = 300


@dataclass(frozen=True)
class OrderConfig:
    name: str
    chain: int
    # 売るトークン・買うトークンのコントラクトアドレス
    sell: str
    buy: str
    # 売る量 (人が読む単位。USDC なら 1000 = 1000 USDC)
    sell_amount: Decimal
    # 指値。3 つのうち 1 つだけ:
    #   min_receive  最低でもこれだけ受け取る (買うトークンの量)
    #   max_price    買うトークン 1 枚あたり、売るトークンを最大これだけ払う (買いの指値)
    #   min_price    売るトークン 1 枚あたり、買うトークンを最低これだけ受け取る (売りの指値)
    min_receive: Optional[Decimal] = None
    max_price: Optional[Decimal] = None
    min_price: Optional[Decimal] = None
    # 見積もりから署名する最低受取量までの余裕 (%)。小さいほど指値に近い所で出るが、約定しにくい
    slippage_percent: str = "0.5"
    # 1 回の注文が生きている秒数 (最大 300)
    expiration_sec: int = 180
    # 設定したら、署名の検証先 (verifyingContract) がこれと違う見積もりには署名しない
    settlement_contract: str = ""
    # OKX が付ける手数料の行 (commissionInfos) があっても署名するか。受取量から更に引かれる恐れがあるので既定は拒否
    allow_commission: bool = False
    # 売るトークンの桁数 (USDC = 6、WETH = 18)。書かなければ OKX に聞く。書いた値が OKX と違えば止まる
    sell_decimals: Optional[int] = None

    def validate(self) -> None:
        if self.sell_amount <= 0:
            raise ValueError(f"{self.name}: sell_amount は正の数")
        limits = [x for x in (self.min_receive, self.max_price, self.min_price) if x is not None]
        if len(limits) != 1 or limits[0] <= 0:
            raise ValueError(f"{self.name}: min_receive / max_price / min_price のうち 1 つだけを正の数で書く")
        if not 1 <= self.expiration_sec <= MAX_EXPIRATION_SEC:
            raise ValueError(f"{self.name}: expiration_sec は 1〜{MAX_EXPIRATION_SEC}")
        if not 0 <= Decimal(self.slippage_percent) <= 100:
            raise ValueError(f"{self.name}: slippage_percent は 0〜100")
        if self.sell == self.buy:
            raise ValueError(f"{self.name}: sell と buy が同じ")

    def min_receive_amount(self) -> Decimal:
        """指値を「最低受取量」(買うトークンの量) に直す"""
        if self.min_receive is not None:
            return self.min_receive
        if self.max_price is not None:
            return self.sell_amount / self.max_price
        return self.sell_amount * self.min_price


@dataclass(frozen=True)
class Config:
    wallet: str
    orders: list[OrderConfig]
    poll_interval_sec: float = 10.0
    state_path: str = "data/okxlimit_state.json"


def load_config(path: str | Path) -> Config:
    raw = tomllib.loads(Path(path).read_text())
    wallet = os.environ.get("OKXLIMIT_WALLET", raw.get("wallet", "")).lower()
    if not (wallet.startswith("0x") and len(wallet) == 42):
        raise ValueError("wallet (自分のウォレットのアドレス) を設定する")
    orders = []
    for o in raw.get("orders", []):
        num = {k: Decimal(str(o[k])) for k in ("sell_amount", "min_receive", "max_price", "min_price") if k in o}
        oc = OrderConfig(
            name=o["name"],
            chain=int(o["chain"]),
            sell=o["sell"].lower(),
            buy=o["buy"].lower(),
            slippage_percent=str(o.get("slippage_percent", "0.5")),
            expiration_sec=int(o.get("expiration_sec", 180)),
            settlement_contract=o.get("settlement_contract", "").lower(),
            allow_commission=bool(o.get("allow_commission", False)),
            sell_decimals=int(o["sell_decimals"]) if "sell_decimals" in o else None,
            **num,
        )
        oc.validate()
        orders.append(oc)
    if not orders:
        raise ValueError("[[orders]] が無い")
    if len({o.name for o in orders}) != len(orders):
        raise ValueError("orders の name は重ならないようにする")
    return Config(
        wallet=wallet,
        orders=orders,
        poll_interval_sec=float(raw.get("poll_interval_sec", 10.0)),
        # VPS では systemd が書き込める場所を環境変数で渡す (deploy/services/okxlimit.service)
        state_path=os.environ.get("OKXLIMIT_STATE_PATH") or raw.get("state_path", "data/okxlimit_state.json"),
    )


def to_raw(amount: Decimal, decimals: int, round_up: bool = False) -> int:
    scaled = amount * (Decimal(10) ** decimals)
    return int(scaled.to_integral_value(rounding=ROUND_CEILING)) if round_up else int(scaled)


def from_raw(raw: int | str, decimals: int) -> Decimal:
    return Decimal(int(raw)) / (Decimal(10) ** decimals)


@dataclass(frozen=True)
class Look:
    """見積もり 1 回ぶんの読み取り"""

    sell_raw: int
    # 署名する最低受取量 (これ未満では約定しない) と、見積もりの受取量 (目安)
    signed_min_raw: int
    quoted_raw: int
    need_raw: int
    sell_decimals: int
    buy_decimals: int
    sell_symbol: str
    buy_symbol: str

    @property
    def hit(self) -> bool:
        return self.signed_min_raw >= self.need_raw

    def text(self) -> str:
        sell = from_raw(self.sell_raw, self.sell_decimals)
        got, need = from_raw(self.signed_min_raw, self.buy_decimals), from_raw(self.need_raw, self.buy_decimals)
        quoted = from_raw(self.quoted_raw, self.buy_decimals)
        price = (sell / got) if got else Decimal(0)
        return (
            f"{sell.normalize():f} {self.sell_symbol} -> 最低 {got.normalize():f} {self.buy_symbol} (見積もり {quoted.normalize():f}) / "
            f"指値 {need.normalize():f} {self.buy_symbol} / 1 {self.buy_symbol} = {price:.6g} {self.sell_symbol}"
        )


def read_quote(cfg: OrderConfig, quote: dict, sell_raw: int) -> Look:
    ft, tt = quote["fromToken"], quote["toToken"]
    sd, bd = int(ft["decimal"]), int(tt["decimal"])
    return Look(
        sell_raw=sell_raw,
        signed_min_raw=int(quote["signData"]["message"]["toTokenAmount"]),
        quoted_raw=int(quote["toTokenAmount"]),
        need_raw=to_raw(cfg.min_receive_amount(), bd, round_up=True),
        sell_decimals=sd,
        buy_decimals=bd,
        sell_symbol=ft.get("tokenSymbol", "?"),
        buy_symbol=tt.get("tokenSymbol", "?"),
    )


def check_before_signing(cfg: OrderConfig, wallet: str, quote: dict, look: Look, now: float) -> list[str]:
    """
    署名してよいかの確認。問題があれば理由を返す (空なら OK)。
    署名する中身は OKX が作るので、頼んだ注文と同じか (誰の・何を・幾ら・いつまで) を自分の目で確かめる
    """
    sd = quote.get("signData") or {}
    m, dom = sd.get("message") or {}, sd.get("domain") or {}
    bad = []
    if sd.get("primaryType") != "Order":
        bad.append(f"primaryType が Order ではない ({sd.get('primaryType')})")
    if int(dom.get("chainId", -1)) != cfg.chain:
        bad.append(f"チェーンが違う ({dom.get('chainId')})")
    if cfg.settlement_contract and str(dom.get("verifyingContract", "")).lower() != cfg.settlement_contract:
        bad.append(f"署名の検証先が設定と違う ({dom.get('verifyingContract')})")
    if str(m.get("owner", "")).lower() != wallet or str(m.get("receiver", "")).lower() != wallet:
        bad.append(f"持ち主か受取先が自分のウォレットではない (owner {m.get('owner')} / receiver {m.get('receiver')})")
    if str(m.get("fromTokenAddress", "")).lower() != cfg.sell or str(m.get("toTokenAddress", "")).lower() != cfg.buy:
        bad.append("売る・買うトークンが設定と違う")
    if int(m.get("fromTokenAmount", -1)) != look.sell_raw:
        bad.append(f"売る量が設定と違う ({m.get('fromTokenAmount')})")
    if not look.hit:
        bad.append("最低受取量が指値に届いていない")
    valid_to = int(m.get("validTo", 0))
    if not now < valid_to <= now + MAX_EXPIRATION_SEC + 60:
        bad.append(f"期限がおかしい (validTo {valid_to})")
    if m.get("commissionInfos") and not cfg.allow_commission:
        bad.append("手数料の行 (commissionInfos) が付いている。受け入れるなら allow_commission = true")
    for side in ("fromToken", "toToken"):
        if (quote.get(side) or {}).get("isHoneyPot"):
            bad.append(f"{side} が honeypot と判定されている")
    return bad


class StateStore:
    """注文ごとの状態をファイルに残す。再起動しても、約定済みの指値をもう一度出さないため"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.data: dict[str, dict] = json.loads(self.path.read_text()) if self.path.exists() else {}

    def get(self, name: str) -> dict:
        return self.data.get(name, {"state": WATCH})

    def put(self, name: str, **fields) -> None:
        self.data[name] = fields
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, ensure_ascii=False))
        tmp.replace(self.path)


@dataclass
class Engine:
    cfg: OrderConfig
    wallet: str
    api: OkxDex
    store: StateStore
    # None ならドライラン (条件が合っても署名しない・注文しない)
    signer: Optional[Signer]
    log: Callable[[str], None]
    clock: Callable[[], float]
    _sell_decimals: Optional[int] = field(default=None, repr=False)
    # 最後に取れた見積もりと、その時刻 (tbf/okxlimit/metrics.py が Grafana に出す)
    last_look: Optional[Look] = field(default=None, repr=False)
    last_quote_at: Optional[float] = field(default=None, repr=False)
    errors: int = field(default=0, repr=False)

    @property
    def state(self) -> dict:
        return self.store.get(self.cfg.name)

    @property
    def done(self) -> bool:
        return self.state["state"] in (FILLED_STATE, STOPPED_STATE)

    async def _quote(self) -> tuple[dict, Look]:
        c = self.cfg
        if self._sell_decimals is None:
            # 売るトークンの桁数は見積もりの返事に入っている。設定に無ければ、ごく少量の見積もりを 1 回引いて知る
            if c.sell_decimals is not None:
                self._sell_decimals = c.sell_decimals
            else:
                try:
                    probe = await self.api.intent_quote(c.chain, c.sell, c.buy, 10**6, self.wallet, c.slippage_percent, c.expiration_sec)
                except OkxError as e:
                    raise OkxError(e.code, f"売るトークンの桁数を調べる見積もりが通らない。設定に sell_decimals を書く ({e.msg})") from None
                self._sell_decimals = int(probe["fromToken"]["decimal"])
        sell_raw = to_raw(c.sell_amount, self._sell_decimals)
        quote = await self.api.intent_quote(c.chain, c.sell, c.buy, sell_raw, self.wallet, c.slippage_percent, c.expiration_sec)
        if int(quote["fromToken"]["decimal"]) != self._sell_decimals:
            # 桁を間違えると売る量が桁違いになる。OKX の返事と合わないなら進まない
            raise ValueError(f"{c.name}: 売るトークンの桁数が合わない (設定 {self._sell_decimals} / OKX {quote['fromToken']['decimal']})")
        look = read_quote(c, quote, sell_raw)
        self.last_look, self.last_quote_at = look, self.clock()
        return quote, look

    async def step(self) -> None:
        """1 回ぶん進める。例外は呼び出し側で記録して、次の回にやり直す"""
        st = self.state
        if st["state"] in (FILLED_STATE, STOPPED_STATE):
            return
        if st["state"] == UNSURE:
            if self.clock() <= st["valid_to"] + 30:
                return
            self.log(f"{self.cfg.name}: 出せたか分からなかった注文の期限が過ぎた。見張りに戻る")
            self.store.put(self.cfg.name, state=WATCH)
        elif st["state"] == SUBMITTED:
            await self._follow(st)
            return
        await self._watch()

    async def _watch(self) -> None:
        c = self.cfg
        quote, look = await self._quote()
        if not look.hit:
            self.log(f"{c.name}: 待ち  {look.text()}")
            return
        problems = check_before_signing(c, self.wallet, quote, look, self.clock())
        if problems:
            self.log(f"{c.name}: 指値に届いたが署名しない: " + " / ".join(problems))
            return
        if self.signer is None:
            self.log(f"{c.name}: 指値に届いた (ドライランなので注文しない)  {look.text()}")
            return
        valid_to = int(quote["signData"]["message"]["validTo"])
        signature = self.signer.sign_typed_data(quote["signData"])
        # ここから先で失敗すると、注文が出たかどうか分からない。先に「不明」と書いてから投げる
        self.store.put(c.name, state=UNSURE, valid_to=valid_to)
        try:
            uid = await self.api.create_order(c.chain, quote, signature)
        except OkxError as e:
            # OKX がはっきり断った = 注文は出ていない
            self.store.put(c.name, state=WATCH)
            self.log(f"{c.name}: 注文を断られた: {e}")
            return
        self.store.put(c.name, state=SUBMITTED, order_uid=uid, valid_to=valid_to)
        self.log(f"{c.name}: 注文を出した  {look.text()}  orderUid {uid}")

    async def _follow(self, st: dict) -> None:
        c, uid = self.cfg, st["order_uid"]
        res = await self.api.order_status(uid)
        status = int(res.get("status", 3))
        text = STATUS_TEXT.get(status, f"不明な状態 {status}")
        if status == FILLED:
            self.store.put(c.name, state=FILLED_STATE, order_uid=uid, sold=res.get("fromTokenAmount"), bought=res.get("toTokenAmount"))
            self.log(f"{c.name}: 約定  売り {res.get('fromTokenAmount')} / 受取 {res.get('toTokenAmount')}  orderUid {uid}")
        elif status in PENDING:
            self.log(f"{c.name}: {text}  orderUid {uid}")
        elif status in RETRYABLE:
            self.store.put(c.name, state=WATCH)
            self.log(f"{c.name}: {text}。見張りに戻る  orderUid {uid}")
        else:
            self.store.put(c.name, state=STOPPED_STATE, order_uid=uid, reason=text)
            self.log(f"{c.name}: {text}。この指値は止めた (直したら reset で戻す)  orderUid {uid}")
