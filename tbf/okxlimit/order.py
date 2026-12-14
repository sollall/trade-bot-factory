"""
指値の本体。OKX の Intent 注文は長くても 300 秒で切れるので、板に置きっぱなしにはできない。
代わりに見積もりを見張り、「署名する最低受取量」が指値を満たしたときだけ注文を出す。

  WATCH --(最低受取量 >= 指値)--> SUBMITTED --(約定)--> FILLED  (終わり。二度と出さない)
     ^                               |
     +---(期限切れ・約定せず)--------+        残高か承認が足りない・取り消し --> STOPPED (人が見る)

注文を出せたか分からないとき (通信エラー) は、その署名が切れる時刻まで UNSURE で待つ。二重に買わないため
"""

from __future__ import annotations

import copy
import json
import os
import re
import tomllib
from dataclasses import dataclass, field, replace
from decimal import ROUND_CEILING, Decimal, localcontext
from pathlib import Path
from typing import Callable, Optional

from tbf.okxlimit.client import FILLED, PENDING, RETRYABLE, STATUS_TEXT, OkxDex, OkxError
from tbf.okxlimit.signer import Signer

WATCH, SUBMITTED, UNSURE, FILLED_STATE, STOPPED_STATE = "watch", "submitted", "unsure", "filled", "stopped"
#: 指値ごとの mode (okxlimit.toml)。本番か paper かは、ここ (コード) で決める
PAPER, LIVE = "paper", "live"
#: Solana のチェーン番号 (OKX の chainIndex)。Intent 注文が無いので、見積もりが届いたら自分で取引を送る (tbf/okxlimit/solana.py)
SOLANA_CHAIN = 501
#: ネイティブの SOL を指す OKX のアドレス (システムプログラム)。wSOL (So111…112) とは別
NATIVE_SOL = "11111111111111111111111111111111"
#: Solana のアドレス (base58 の 32 バイト)。大文字小文字を区別するので、小文字にそろえない
_SOLANA_ADDRESS = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")
#: Solana の指値だけに書ける設定
_SOLANA_ONLY_KEYS = ("max_price_impact_percent", "max_fee_lamports", "max_account_cost_lamports", "buy_decimals")
#: 注文の出し先。intent = Intent 注文 (自分の鍵で署名)、agentic = OKX Agentic Wallet の指値 (tbf/okxlimit/agentic.py)
INTENT, AGENTIC = "intent", "agentic"
#: Agentic Wallet の指値 (onchainos strategy) が使えるチェーン
AGENTIC_CHAINS = (1, 56, 196, 501, 8453, 42161)
#: OKX の上限 (見積もりの expiration は最大 300 秒)
MAX_EXPIRATION_SEC = 300
#: 置きっぱなし (resting) の注文を OKX に断られたら、この秒数は置きっぱなしを試さない (その間はふつうに見張る)
REST_BACKOFF_SEC = 300
#: 出した注文の履歴 (StateStore)。指値ごとに新しい方からこの件数だけ残す。Grafana の表に出す (tbf/okxlimit/metrics.py)
HISTORY_KEY, HISTORY_KEEP = "_history", 50
#: ドライランで「本番なら注文を出していた」ものの履歴。本物の履歴とは別に残す (本物を押し出さない・回数に数えない)
DRY_HISTORY_KEY = "_dry_history"
#: [[books]] の持ち高の帳簿
BOOKS_KEY = "_books"
#: 履歴の「結果」。出した直後は pending、通信が切れて出たか分からないものは unsure
R_PENDING, R_UNSURE, R_FILLED, R_DRY_RUN = "pending", "unsure", "filled", "dry_run"
# intent/order-status の status (tbf/okxlimit/client.py の STATUS_TEXT と同じ番号)
RESULT_OF_STATUS = {FILLED: R_FILLED, -7: "expired", -1: "no_fill", -6: "insufficient", -2: "cancelled"}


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
    # true なら、見積もりが指値に届くのを待たず、最低受取量を指値にした注文を先に出しておく (切れるたびに出し直す)。
    # 見に行く間隔より短い動きも、注文が生きている間ならソルバーが拾える。OKX が受け付けるかは本物で未確認 (docs/okxlimit.md)
    resting: bool = False
    # 売るトークンの桁数 (USDC = 6、WETH = 18)。書かなければ OKX に聞く。書いた値が OKX と違えば止まる
    sell_decimals: Optional[int] = None
    # "live" なら本当に注文する。"paper" (既定) は見張ってログと履歴を残すだけで、署名も注文もしない。
    # live にするのは、人間が明示的に指示したときだけ (CLAUDE.md)
    mode: str = PAPER
    # "agentic" なら、OKX Agentic Wallet に置きっぱなしの指値を預ける (tbf/okxlimit/agentic.py)。値段が届いたら OKX が成り行きで実行する。
    # ウォレットは onchainos にログインして作る専用のもの。max_price か min_price (米ドルの値段) で書き、resting は付けない
    venue: str = INTENT
    # venue = "agentic" だけ。値段を固定で書く代わりに、置く直前の相場から offset_percent (%) 離した所に置く。
    # side = "buy" なら買うトークンの値段の下、"sell" なら売るトークンの値段の上。max_price / min_price とは同時に書かない。
    # 置いたあとは動かさない (期限の 7 日で切れたら、そのときの相場で置き直す)
    side: str = ""
    offset_percent: Optional[Decimal] = None
    # offset_percent の指値を、この秒数ごとに見直す (0 なら見直さない)。置いた値段が、いまの相場から決まる値段と
    # replace_drift_percent (%) 以上ずれていたら、取り消して置き直す (0 なら毎回置き直す)
    replace_sec: int = 0
    replace_drift_percent: Decimal = Decimal("0.3")
    # --- Solana (chain = 501) の指値だけが使う (tbf/okxlimit/solana.py) ---
    # OKX が返す値段への影響 (priceImpactPercent) の大きさがこれ (%) を超える取引は送らない
    max_price_impact_percent: str = "3"
    # ネットワーク手数料 (優先手数料を含む。lamports。1 SOL = 10 億 lamports) がこれを超える取引は送らない。既定は 0.005 SOL
    max_fee_lamports: int = 5_000_000
    # 手数料のほかに、1 回の取引でウォレットの SOL が減ってよい上限 (lamports)。買うトークンの口座を初めて作る費用 (約 0.002 SOL) のぶん。
    # 試し実行で「SOL の減り > max_fee_lamports + これ」なら送らない。既定は 0.003 SOL
    max_account_cost_lamports: int = 3_000_000
    # 買うトークンの桁数 (wSOL = 9)。Solana では sell_decimals と両方を必ず書く。OKX の返事やチェーンのミントと違えば送らない
    buy_decimals: Optional[int] = None
    # --- ここから下は [[books]] (tbf/okxlimit/book.py) が組み立てる指値だけが使う。[[orders]] には書けない ---
    # 相場に付いていく指値: 見積もりの受取量より、これ (%) だけ多く受け取れるときだけ約定する。resting と組で使う。
    # 基準は「今の見積もり」と「1 つ前の見積もり」の良い方。見積もりを取った瞬間だけ値段が飛んでいても、悪い指値にならない
    premium_percent: Optional[Decimal] = None
    # 今の値段で出す (持ち高の解消)。OKX の見積もりの最低受取量のまま出す。
    # ただし 1 つ前の見積もりから jump_guard_percent より悪くなっていたら、その回は見送る (一瞬の下げで投げない)
    at_market: bool = False
    jump_guard_percent: Decimal = Decimal("1")
    # 値段の向き。true なら売るトークン 1 枚で受け取る量 (min_price と同じ向き)
    price_per_sold: bool = False

    def validate(self) -> None:
        if not self.name or self.name.startswith("_"):
            raise ValueError(f"orders の name は空や _ 始まりにしない ({self.name!r})")
        if self.sell_amount <= 0:
            raise ValueError(f"{self.name}: sell_amount は正の数")
        if self.mode not in (PAPER, LIVE):
            raise ValueError(f"{self.name}: mode は \"paper\" か \"live\" ({self.mode!r})")
        limits = [x for x in (self.min_receive, self.max_price, self.min_price, self.premium_percent, self.offset_percent) if x is not None]
        if self.at_market:
            if limits or self.resting:
                raise ValueError(f"{self.name}: at_market に指値や resting は付けない")
        elif len(limits) != 1 or limits[0] <= 0:
            raise ValueError(f"{self.name}: min_receive / max_price / min_price のうち 1 つだけを正の数で書く")
        if self.premium_percent is not None and not self.resting:
            raise ValueError(f"{self.name}: premium_percent は resting と組で使う")
        if self.jump_guard_percent < 0:
            raise ValueError(f"{self.name}: jump_guard_percent は 0 以上")
        if not 1 <= self.expiration_sec <= MAX_EXPIRATION_SEC:
            raise ValueError(f"{self.name}: expiration_sec は 1〜{MAX_EXPIRATION_SEC}")
        if not 0 <= Decimal(self.slippage_percent) <= 100:
            raise ValueError(f"{self.name}: slippage_percent は 0〜100")
        if self.sell == self.buy:
            raise ValueError(f"{self.name}: sell と buy が同じ")
        if self.venue not in (INTENT, AGENTIC):
            raise ValueError(f"{self.name}: venue は \"intent\" か \"agentic\" ({self.venue!r})")
        if (self.offset_percent is not None or self.side) and self.venue != AGENTIC:
            raise ValueError(f"{self.name}: side / offset_percent は venue = \"agentic\" の指値だけに書ける")
        if self.venue == AGENTIC:
            if self.offset_percent is not None:
                if self.side not in ("buy", "sell"):
                    raise ValueError(f"{self.name}: offset_percent には side = \"buy\" か \"sell\" を付ける")
                if not 0 < self.offset_percent < 50:
                    raise ValueError(f"{self.name}: offset_percent は 0 より大きく 50 未満")
            if self.replace_sec and (self.offset_percent is None or self.replace_sec < 60):
                raise ValueError(f"{self.name}: replace_sec は offset_percent と組で、60 以上 (0 なら見直さない)")
            if self.replace_drift_percent < 0:
                raise ValueError(f"{self.name}: replace_drift_percent は 0 以上")
            if self.offset_percent is None and self.side:
                raise ValueError(f"{self.name}: side は offset_percent と組で書く (固定の値段なら max_price = 買い / min_price = 売り)")
            if self.chain not in AGENTIC_CHAINS:
                raise ValueError(f"{self.name}: venue = \"agentic\" が使えるチェーンは {AGENTIC_CHAINS}")
            if self.resting or self.follows_market or (self.max_price is None and self.min_price is None and self.offset_percent is None):
                raise ValueError(
                    f"{self.name}: venue = \"agentic\" は max_price か min_price (米ドルの値段)、または side + offset_percent で書く。"
                    "resting は付けない (注文は初めから OKX 側に置かれる)"
                )
            if self.sell_decimals is None:
                raise ValueError(f"{self.name}: venue = \"agentic\" の指値には sell_decimals を書く (USDT (BNB チェーン) = 18、USDC = 6)")
            return
        if self.chain == SOLANA_CHAIN:
            if self.resting or self.follows_market:
                raise ValueError(
                    f"{self.name}: Solana (chain = 501) では resting (置きっぱなし) は使えない。"
                    "Solana には置いておける Intent 注文が無く、見積もりが指値に届いたときに自分で取引を送る方式だけ"
                )
            for key in ("sell", "buy"):
                if not _SOLANA_ADDRESS.fullmatch(getattr(self, key)):
                    raise ValueError(f"{self.name}: {key} が Solana のアドレス (base58) ではない ({getattr(self, key)!r})")
            if not 0 < Decimal(self.max_price_impact_percent) <= 100:
                raise ValueError(f"{self.name}: max_price_impact_percent は 0 より大きく 100 以下")
            if self.max_fee_lamports <= 0 or self.max_account_cost_lamports < 0:
                raise ValueError(f"{self.name}: max_fee_lamports は正の数、max_account_cost_lamports は 0 以上")
            for key in ("sell_decimals", "buy_decimals"):
                v = getattr(self, key)
                if v is None or not 0 <= v <= 18:
                    raise ValueError(
                        f"{self.name}: Solana の指値には sell_decimals と buy_decimals の両方を書く (USDC = 6、wSOL = 9)。"
                        "桁数を OKX の返事だけで決めると、返事が違っていたときに指値が桁違いになる"
                    )
            if self.mode == LIVE and NATIVE_SOL in (self.sell, self.buy):
                raise ValueError(
                    f"{self.name}: ネイティブの SOL (1111…) を売り買いする指値は、live では出せない (paper だけ)。"
                    "送る前の照合がトークンの口座でしかできないため。wSOL (So11111111111111111111111111111111111111112) を使う"
                )

    def min_receive_amount(self) -> Decimal:
        """指値を「最低受取量」(買うトークンの量) に直す"""
        if self.min_receive is not None:
            return self.min_receive
        if self.max_price is not None:
            return self.sell_amount / self.max_price
        return self.sell_amount * self.min_price

    def price(self, sell: Decimal, buy: Decimal) -> Optional[Decimal]:
        """売る量と受け取る量を「値段」に直す。向きは指値の書き方に合わせる:
        min_price (売りの指値) なら売るトークン 1 枚で受け取る量、ほかは買うトークン 1 枚に払う量"""
        if self.min_price is not None or self.price_per_sold or self.side == "sell":
            return buy / sell if sell else None
        return sell / buy if buy else None

    @property
    def follows_market(self) -> bool:
        """指値が見積もりから決まる (premium_percent / at_market)"""
        return self.at_market or self.premium_percent is not None


@dataclass(frozen=True)
class Config:
    wallet: str
    orders: list[OrderConfig]
    poll_interval_sec: float = 10.0
    state_path: str = "data/okxlimit_state.json"
    # [[books]]: 相場に付いていく指値を両側に置き、持ち高が偏ったら少しずつ解消する (tbf/okxlimit/book.py の BookConfig)
    books: tuple = ()
    # Solana の指値 (chain = 501) のウォレット。EVM の wallet とは別。mode = "live" の Solana の指値があるときだけ要る
    solana_wallet: str = ""
    # Solana の RPC。空なら公開の RPC。環境変数 ARB_RPC_SOLANA が優先 (tbf/okxlimit/__main__.py)
    solana_rpc: str = ""

    @property
    def live_names(self) -> list[str]:
        """mode = "live" の指値と book の名前"""
        return [x.name for x in (*self.orders, *self.books) if x.mode == LIVE]

    @property
    def live_solana_names(self) -> list[str]:
        """mode = "live" のうち、Solana の指値 (Solana 用の鍵で署名する)"""
        return [o.name for o in self.orders if o.mode == LIVE and o.chain == SOLANA_CHAIN and o.venue != AGENTIC]

    @property
    def live_agentic_names(self) -> list[str]:
        """mode = "live" のうち、Agentic Wallet の指値 (鍵は要らない。onchainos のログインが要る)"""
        return [o.name for o in self.orders if o.mode == LIVE and o.venue == AGENTIC]

    @property
    def live_evm_names(self) -> list[str]:
        """mode = "live" のうち、EVM の鍵で署名するもの (Solana と Agentic Wallet の指値を除く)"""
        skip = set(self.live_solana_names) | set(self.live_agentic_names)
        return [n for n in self.live_names if n not in skip]


def load_config(path: str | Path) -> Config:
    raw = tomllib.loads(Path(path).read_text())
    wallet = os.environ.get("OKXLIMIT_WALLET", raw.get("wallet", "")).lower()
    solana_wallet = os.environ.get("OKXLIMIT_SOLANA_WALLET") or raw.get("solana_wallet", "")
    if solana_wallet and not _SOLANA_ADDRESS.fullmatch(solana_wallet):
        raise ValueError("solana_wallet (OKXLIMIT_SOLANA_WALLET) が Solana のアドレス (base58) ではない")
    orders = []
    for o in raw.get("orders", []):
        num = {k: Decimal(str(o[k])) for k in ("sell_amount", "min_receive", "max_price", "min_price", "offset_percent", "replace_drift_percent") if k in o}
        chain = int(o["chain"])
        venue = str(o.get("venue", INTENT))
        # Agentic Wallet の Solana の指値は、Solana 用の設定 (自分で取引を送るときの歯止め) を使わない
        solana = chain == SOLANA_CHAIN and venue != AGENTIC
        extra = {"venue": venue, "side": str(o.get("side", "")), "replace_sec": int(o.get("replace_sec", 0))}
        if solana:
            # Solana のアドレスは大文字小文字を区別する。小文字にそろえない
            addr = str
            if "max_price_impact_percent" in o:
                extra["max_price_impact_percent"] = str(o["max_price_impact_percent"])
            for key in ("max_fee_lamports", "max_account_cost_lamports", "buy_decimals"):
                if key in o:
                    extra[key] = int(o[key])
        else:
            addr = str if chain == SOLANA_CHAIN else str.lower
            written = [k for k in _SOLANA_ONLY_KEYS if k in o]
            if written:
                raise ValueError(f"{o['name']}: {' / '.join(written)} は Solana (chain = 501) の指値だけに書ける")
        oc = OrderConfig(
            name=o["name"],
            chain=chain,
            sell=addr(o["sell"]),
            buy=addr(o["buy"]),
            slippage_percent=str(o.get("slippage_percent", "0.5")),
            expiration_sec=int(o.get("expiration_sec", 180)),
            settlement_contract=addr(o.get("settlement_contract", "")),
            allow_commission=bool(o.get("allow_commission", False)),
            resting=bool(o.get("resting", False)),
            sell_decimals=int(o["sell_decimals"]) if "sell_decimals" in o else None,
            mode=str(o.get("mode", PAPER)),
            **num,
            **extra,
        )
        oc.validate()
        orders.append(oc)
    for b in raw.get("books", []):
        if int(b.get("chain", 0)) == SOLANA_CHAIN:
            raise ValueError(
                f"{b.get('name')}: [[books]] は Solana (chain = 501) では使えない。"
                "books は置きっぱなしの注文 (Intent 注文) で動くが、Solana にはそれが無い"
            )
    from tbf.okxlimit.book import parse_books  # ここで読む (book.py がこのファイルを使うので)

    books = parse_books(raw.get("books", []))
    if not orders and not books:
        raise ValueError("[[orders]] も [[books]] も無い")
    # EVM のウォレットは、EVM の指値か book があるときだけ要る (Solana の指値だけなら要らない)
    if (books or any(o.chain != SOLANA_CHAIN and o.venue != AGENTIC for o in orders)) and not (wallet.startswith("0x") and len(wallet) == 42):
        raise ValueError("wallet (自分のウォレットのアドレス) を設定する")
    names = [o.name for o in orders] + [n for b in books for n in b.leg_names]
    if len(set(names)) != len(names):
        raise ValueError("orders と books の name は重ならないようにする (books は <name>-buy / <name>-sell を使う)")
    return Config(
        wallet=wallet,
        orders=orders,
        poll_interval_sec=float(raw.get("poll_interval_sec", 10.0)),
        # VPS では systemd が書き込める場所を環境変数で渡す (deploy/services/okxlimit.service)
        state_path=os.environ.get("OKXLIMIT_STATE_PATH") or raw.get("state_path", "data/okxlimit_state.json"),
        books=tuple(books),
        solana_wallet=solana_wallet,
        solana_rpc=str(raw.get("solana_rpc", "")),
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


@dataclass(frozen=True)
class Prices:
    """値段で見た指値と見積もり (向きは OrderConfig.price)。買いは signed <= limit、売りは signed >= limit で指値に届いている"""

    limit: Optional[Decimal]
    signed: Optional[Decimal]
    quoted: Optional[Decimal]


def prices(cfg: OrderConfig, look: Look) -> Prices:
    sell = from_raw(look.sell_raw, look.sell_decimals)
    return Prices(*(cfg.price(sell, from_raw(raw, look.buy_decimals)) for raw in (look.need_raw, look.signed_min_raw, look.quoted_raw)))


def _num(x: Optional[Decimal]) -> Optional[float]:
    return None if x is None else float(f"{x:.8g}")


def need_from_market(cfg: OrderConfig, quoted_raw: int, sell_raw: int, prev: Optional["Look"]) -> int:
    """相場に付いていく指値 (premium_percent / at_market) の、受け取りたい量の下限。
    prev は 1 つ前の見積もり。売る量が違ってもよいように、売る量あたりの受取量で比べる"""
    with localcontext() as ctx:
        ctx.prec = 80
        fresh = Decimal(quoted_raw)
        old = Decimal(prev.quoted_raw) * sell_raw / prev.sell_raw if prev is not None and prev.sell_raw else None
        if cfg.premium_percent is not None:
            ref = max(fresh, old) if old is not None else fresh
            need = ref * (1 + cfg.premium_percent / 100)
        else:
            slip = 1 - Decimal(cfg.slippage_percent) / 100
            # OKX が付けた余裕 (slippage) が頼んだ通りか。少しの丸めは許す
            need = fresh * slip * Decimal("0.999")
            if old is not None:
                need = max(need, old * (1 - cfg.jump_guard_percent / 100) * slip)
        return max(1, int(need.to_integral_value(rounding=ROUND_CEILING)))


def read_quote(cfg: OrderConfig, quote: dict, sell_raw: int, prev: Optional["Look"] = None) -> Look:
    ft, tt = quote["fromToken"], quote["toToken"]
    sd, bd = int(ft["decimal"]), int(tt["decimal"])
    quoted_raw = int(quote["toTokenAmount"])
    if cfg.follows_market:
        if quoted_raw <= 0 or sell_raw <= 0:
            # 見積もりが基準そのものなので、空の見積もりからは指値を作らない
            raise ValueError(f"{cfg.name}: 見積もりの受取量が 0。基準にできない")
        need_raw = need_from_market(cfg, quoted_raw, sell_raw, prev)
    else:
        need_raw = to_raw(cfg.min_receive_amount(), bd, round_up=True)
    return Look(
        sell_raw=sell_raw,
        signed_min_raw=int(quote["signData"]["message"]["toTokenAmount"]),
        quoted_raw=quoted_raw,
        need_raw=need_raw,
        sell_decimals=sd,
        buy_decimals=bd,
        sell_symbol=ft.get("tokenSymbol", "?"),
        buy_symbol=tt.get("tokenSymbol", "?"),
    )


def rest_at_limit(quote: dict, look: Look) -> tuple[dict, Look]:
    """見積もりの写しを作り、署名する最低受取量だけを指値に書き換える (置きっぱなしの注文)。ほかの値は OKX が返したまま"""
    q = copy.deepcopy(quote)
    m = q["signData"]["message"]
    m["toTokenAmount"] = type(m["toTokenAmount"])(look.need_raw)
    return q, replace(look, signed_min_raw=look.need_raw)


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
        self._save()

    # --- [[books]] の持ち高の帳簿 (tbf/okxlimit/book.py) ---

    def book(self, name: str) -> dict:
        return dict(self.data.get(BOOKS_KEY, {}).get(name, {}))

    def put_book(self, name: str, **fields) -> None:
        self.data.setdefault(BOOKS_KEY, {})[name] = fields
        self._save()

    # --- 出した注文の履歴 (指値ごとに新しい方から HISTORY_KEEP 件)。reset しても消さない ---
    # dry=True はドライランの「本番なら出していた」履歴。本物とは別の棚で、通し番号も別

    def _hist(self, name: str, dry: bool = False) -> dict:
        key = DRY_HISTORY_KEY if dry else HISTORY_KEY
        return self.data.setdefault(key, {}).setdefault(name, {"total": 0, "items": []})

    def history(self, name: str, dry: bool = False) -> list[dict]:
        key = DRY_HISTORY_KEY if dry else HISTORY_KEY
        return list(self.data.get(key, {}).get(name, {}).get("items", []))

    def submissions_total(self, name: str) -> int:
        return int(self.data.get(HISTORY_KEY, {}).get(name, {}).get("total", 0))

    def record(self, name: str, dry: bool = False, **entry) -> None:
        """注文を 1 件足す。seq は指値ごとの通し番号 (出した回数)"""
        h = self._hist(name, dry)
        h["total"] += 1
        h["items"] = (h["items"] + [{"seq": h["total"], **entry}])[-HISTORY_KEEP:]
        self._save()

    def close(self, name: str, uid: str, **fields) -> None:
        """その orderUid の履歴に結果を書く。履歴に無ければ (古い版が出した注文) 何もしない"""
        for item in reversed(self._hist(name)["items"]):
            if item.get("uid") == uid:
                item.update(fields)
                self._save()
                return

    def _save(self) -> None:
        """一時ファイルに書いて入れ替える。電源が落ちても「送った」の記録が消えないように、ディスクまで書かせる (fsync)"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(self.data, indent=1, ensure_ascii=False))
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(self.path)
        try:
            # 入れ替え (名前の付け替え) そのものも、ディレクトリを fsync して残す
            fd = os.open(self.path.parent, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass  # ディレクトリの fsync ができないファイルシステムもある。中身はもう書けている
        finally:
            os.close(fd)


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
    # その 1 つ前の見積もり。相場に付いていく指値の基準に使う
    prev_look: Optional[Look] = field(default=None, repr=False)
    last_quote_at: Optional[float] = field(default=None, repr=False)
    errors: int = field(default=0, repr=False)
    # ドライランで指値に届いている間 True。届いた瞬間だけ履歴に書くため (届いている間ずっと書くと履歴が埋まる)
    _dry_hit: bool = field(default=False, repr=False)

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
        self.prev_look = self.last_look
        look = read_quote(c, quote, sell_raw, self.prev_look)
        self.last_look, self.last_quote_at = look, self.clock()
        return quote, look

    async def step(self) -> None:
        """1 回ぶん進める。例外は呼び出し側で記録して、次の回にやり直す"""
        was_submitted = self.state["state"] == SUBMITTED
        if not await self.settle():
            return
        # 置きっぱなしは、切れたらすぐ出し直す (次の回まで待つと、その間が空く)
        if was_submitted and not self.cfg.resting:
            return
        await self._watch()

    async def settle(self) -> bool:
        """出ている注文の結果を見るだけで、新しくは出さない。新しく出してよい状態 (見張り) なら True"""
        st = self.state
        if st["state"] == UNSURE:
            if self.clock() <= st["valid_to"] + 30:
                return False
            self.log(f"{self.cfg.name}: 出せたか分からなかった注文の期限が過ぎた。見張りに戻る")
            self.store.put(self.cfg.name, state=WATCH)
        elif st["state"] == SUBMITTED:
            await self._follow(st)
        return self.state["state"] == WATCH

    async def _watch(self) -> None:
        c = self.cfg
        quote, look = await self._quote()
        if c.follows_market and self.prev_look is None:
            # 見積もり 1 回だけを基準にしない。取った瞬間だけ値段が飛んでいると、悪い指値を置いてしまう
            self.log(f"{c.name}: 基準の値段を取った。次の回から出す  {look.text()}")
            return
        if c.follows_market:
            # 1 つ前の見積もりから大きく動いていたら、どちらかがおかしいかもしれない。この回は出さず、次の回に見直す
            prev = self.prev_look
            move = abs(Decimal(look.quoted_raw) * prev.sell_raw / (Decimal(prev.quoted_raw) * look.sell_raw) - 1) * 100
            if move > c.jump_guard_percent:
                self.log(f"{c.name}: 値段が前の見積もりから {move:.2f}% 動いた。この回は見送る  {look.text()}")
                return
        resting = False
        if not look.hit:
            self._dry_hit = False
            if not c.resting or self.clock() < self.state.get("rest_after", 0):
                self.log(f"{c.name}: 待ち  {look.text()}")
                return
            market = look.text()
            quote, look = rest_at_limit(quote, look)
            resting = True
        problems = check_before_signing(c, self.wallet, quote, look, self.clock())
        if problems:
            self.log(f"{c.name}: 指値に届いたが署名しない: " + " / ".join(problems))
            return
        if self.signer is None:
            if resting:
                self.log(f"{c.name}: 待ち (本番なら指値で置きっぱなしの注文を出す。ドライランなので出さない)  {market}")
            else:
                self.log(f"{c.name}: 指値に届いた (ドライランなので注文しない)  {look.text()}")
                if not self._dry_hit:
                    # 本番ならここで注文を出していた。Grafana の履歴で見られるように、届いた瞬間を 1 行残す
                    self._dry_hit = True
                    pr = prices(c, look)
                    self.store.record(
                        c.name, dry=True, uid="", result=R_DRY_RUN, at=round(self.clock(), 3),
                        limit_price=_num(pr.limit), signed_price=_num(pr.signed), quoted_price=_num(pr.quoted),
                    )
            return
        valid_to = int(quote["signData"]["message"]["validTo"])
        signature = self.signer.sign_typed_data(quote["signData"])
        # ここから先で失敗すると、注文が出たかどうか分からない。先に「不明」と書いてから投げる
        self.store.put(c.name, state=UNSURE, valid_to=valid_to)
        pr = prices(c, look)
        entry = dict(at=round(self.clock(), 3), valid_to=valid_to, limit_price=_num(pr.limit), signed_price=_num(pr.signed), quoted_price=_num(pr.quoted))
        try:
            uid = await self.api.create_order(c.chain, quote, signature)
        except OkxError as e:
            # OKX がはっきり断った = 注文は出ていない
            if resting:
                self.store.put(c.name, state=WATCH, rest_after=self.clock() + REST_BACKOFF_SEC)
                self.log(f"{c.name}: 置きっぱなしの注文を断られた。{REST_BACKOFF_SEC} 秒はふつうに見張る: {e}")
            else:
                self.store.put(c.name, state=WATCH)
                self.log(f"{c.name}: 注文を断られた: {e}")
            return
        except Exception:
            # 出たかどうか分からない (状態は UNSURE のまま)。履歴にも「不明」で残して、呼び出し側に返す
            self.store.record(c.name, uid="", result=R_UNSURE, **entry)
            raise
        self.store.record(c.name, uid=uid, result=R_PENDING, **entry)
        # sell_raw / min_raw は [[books]] の帳簿が使う (約定したら、売った量と最低でも受け取った量)
        self.store.put(c.name, state=SUBMITTED, order_uid=uid, valid_to=valid_to, sell_raw=look.sell_raw, min_raw=look.signed_min_raw)
        self.log(f"{c.name}: {'指値で置きっぱなしの注文を出した' if resting else '注文を出した'}  {look.text()}  orderUid {uid}")

    async def _follow(self, st: dict) -> None:
        c, uid = self.cfg, st["order_uid"]
        res = await self.api.order_status(uid)
        status = int(res.get("status", 3))
        text = STATUS_TEXT.get(status, f"不明な状態 {status}")
        if status not in PENDING:
            self.store.close(c.name, uid, result=RESULT_OF_STATUS.get(status, f"status_{status}"), closed_at=round(self.clock(), 3))
        if status == FILLED:
            self.store.put(
                c.name, state=FILLED_STATE, order_uid=uid, sold=res.get("fromTokenAmount"), bought=res.get("toTokenAmount"),
                sell_raw=st.get("sell_raw"), min_raw=st.get("min_raw"),
            )
            self.log(f"{c.name}: 約定  売り {res.get('fromTokenAmount')} / 受取 {res.get('toTokenAmount')}  orderUid {uid}")
        elif status in PENDING:
            self.log(f"{c.name}: {text}  orderUid {uid}")
        elif status in RETRYABLE:
            self.store.put(c.name, state=WATCH)
            self.log(f"{c.name}: {text}。見張りに戻る  orderUid {uid}")
        else:
            self.store.put(c.name, state=STOPPED_STATE, order_uid=uid, reason=text)
            self.log(f"{c.name}: {text}。この指値は止めた (直したら reset で戻す)  orderUid {uid}")
