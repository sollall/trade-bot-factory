"""
設定 (gap-paradex.toml) の読み込み。通信はしない (`config` でも使う)。

合意仕様 (docs/strategy-reviews/sr-20261221-paradex-gap.md の「合意仕様」) の入口・出口・費用の数字が既定値。
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field, fields, replace
from pathlib import Path

PAPER, LIVE = "paper", "live"
AT_OR_BETTER, SAME_PRICE = "at_or_better", "same_price"
KEEP, MARKET = "keep", "market"
GRID, ON_HEDGE, ON_LEAD = "grid", "hedge", "lead"
BINANCE, HYPERLIQUID = "binance", "hyperliquid"


@dataclass(frozen=True)
class Fees:
    # Paradex のプロの手数料 (文書の値)。API の設定には maker 0 / taker 0.02% とあり、食い違いは未解決 (調査リポジトリの [[Paradex]])
    pdx_maker: float = 0.00005
    pdx_taker: float = 0.00045
    bn_taker: float = 0.0005
    # Hyperliquid の標準の perp、いちばん下の段
    hl_taker: float = 0.00045


@dataclass(frozen=True)
class PaperParams:
    """paper の約定判定にだけ使う遅れ。live では本物の遅れになる"""

    # 指値を置く・置き直す・取り消すのが効くまで
    order_latency_ms: int = 500
    # 約定を見てから Binance のヘッジが約定するまで
    hedge_latency_ms: int = 1000


@dataclass(frozen=True)
class Config:
    mode: str = PAPER
    # ヘッジ先と基準の値段。gap-paradex は hyperliquid だけ (load_config)。binance は、この型を共用する gap-aster・gap-hyperliquid のために残す
    hedge: str = BINANCE
    # Binance の最後の約定値からの距離 (買いは下、売りは上)
    gap_pct: float = 0.05
    # 片側の指値の額の上限 (USD)。1 回の取得 (最初の約定から取り消しが効くまで) の合計もこれまで。合意仕様の主評価は 1 万ドル
    order_usd: float = 10000.0
    # 全銘柄の未決済 (Paradex の持ち高の額) の合計の上限。約定のたびに見て、超える分の入口の約定は作らず、全銘柄の入口を取り消す。
    # 合意仕様には無い (再生は上限なし)。既定は実質上限なし。live では人が決める
    max_open_usd: float = 1_000_000.0
    # 置き直しの間隔
    grid_sec: float = 5.0
    # 格子の間にも指値を逃がすか (dexgap だけ): grid = しない / hedge = ヘッジ先が動いたら / lead = Binance が動いても
    requote: str = GRID
    # 指値と値段の差が、決めた距離よりこの割合だけ縮んだら、すぐ置き直す
    requote_move: float = 0.002
    # ふだんのずれ (取引所がいつも高い・安い分) を、直前のこの時間の中央値で決めて基準に足す (dexgap だけ)。0 = 足さない
    usual_hours: float = 0.0
    # ふだんのずれがこれより大きい銘柄には入らない
    usual_max: float = 0.03
    # 置き直し方の違う仮想口座を、同じ受信データで並べて記録する (dexgap だけ)
    compare: bool = False
    # Binance の最後の約定値がこれより古ければ、その銘柄は置かない
    max_ref_age_sec: float = 10.0
    # 自分の値段を厳密に通過した通常約定の量のうち、自分が取れたとみなす割合 (合意仕様の主評価は入口 0.5・出口 0.5)
    entry_fill_fraction: float = 0.5
    exit_fill_fraction: float = 0.5
    # paper で記録する「先客」の範囲 (取得の量からは引かない): at_or_better = 同値とより良い値段の段 / same_price = 同値の段だけ
    ahead_scope: str = AT_OR_BETTER
    # この時間で閉じきれない分の扱い: keep = 記録して指値を続ける / market = Paradex の板を食って閉じる (taker)
    max_hold_hours: float = 24.0
    after_max_hold: str = KEEP
    # 残りを記録する時点 (最初の約定からの分)
    remain_checkpoints_min: tuple[float, ...] = (15.0, 60.0, 1440.0)
    # 出口の指値が板を跨ぐとき (指値側の値段が基準より有利なまま動かないとき)、跨がない所まで有利な側に寄せて置く。
    # false なら断られて次の格子を待つ (合意仕様。gap-paradex はこちら)
    exit_inside: bool = False
    # 名前は同じでも値段の比がこれ以上ずれる組は別物として外す (例: Paradex の BB と Binance の BBUSDT)
    ratio_bad: float = 0.10
    # 外す銘柄 (Paradex の名前)。markets が空でなければ、その銘柄だけ
    exclude: tuple[str, ...] = ("BB-USD-PERP",)
    # Hyperliquid の標準の perp のほかに使う、別の運営者の市場 (HIP-3)。いまは "xyz" (株・商品・指数・為替) だけ
    hl_dexes: tuple[str, ...] = ()
    markets: tuple[str, ...] = ()
    fees: Fees = field(default_factory=Fees)
    paper: PaperParams = field(default_factory=PaperParams)

    @property
    def hedge_taker(self) -> float:
        return self.fees.hl_taker if self.hedge == HYPERLIQUID else self.fees.bn_taker

    @property
    def hedge_label(self) -> str:
        return "Hyperliquid" if self.hedge == HYPERLIQUID else "Binance"

    def validate(self) -> None:
        if self.hedge not in (BINANCE, HYPERLIQUID):
            raise ValueError(f'hedge は "binance" か "hyperliquid" (いま {self.hedge!r})')
        if self.mode not in (PAPER, LIVE):
            raise ValueError(f'mode は "paper" か "live" (いま {self.mode!r})')
        if not 0 < self.gap_pct < 0.5:
            raise ValueError("gap_pct は 0 より大きく 0.5 より小さい")
        if self.order_usd <= 0 or self.max_open_usd <= 0:
            raise ValueError("order_usd と max_open_usd は正")
        if not 1 <= self.grid_sec <= 300:
            raise ValueError("grid_sec は 1 から 300")
        if not (0 < self.entry_fill_fraction <= 1 and 0 < self.exit_fill_fraction <= 1):
            raise ValueError("entry_fill_fraction と exit_fill_fraction は 0 より大きく 1 以下")
        if self.ahead_scope not in (AT_OR_BETTER, SAME_PRICE):
            raise ValueError('ahead_scope は "at_or_better" か "same_price"')
        if self.after_max_hold not in (KEEP, MARKET):
            raise ValueError('after_max_hold は "keep" か "market"')
        if set(self.hl_dexes) - {"xyz"} or (self.hl_dexes and self.hedge != HYPERLIQUID):
            raise ValueError('hl_dexes は ["xyz"] だけ (ヘッジ先が hyperliquid のとき)')
        if self.requote not in (GRID, ON_HEDGE, ON_LEAD) or not 0 < self.requote_move < self.gap_pct:
            raise ValueError('requote は "grid" "hedge" "lead"、requote_move は 0 より大きく gap_pct より小さい')
        if not 0 <= self.usual_hours <= 72 or not 0 < self.usual_max <= 0.1:
            raise ValueError("usual_hours は 0 から 72、usual_max は 0 より大きく 0.1 以下")
        if self.max_hold_hours <= 0 or self.max_ref_age_sec <= 0:
            raise ValueError("max_hold_hours と max_ref_age_sec は正")
        if any(not 0 <= v < 0.01 for v in (self.fees.pdx_maker, self.fees.pdx_taker, self.fees.bn_taker, self.fees.hl_taker)):
            raise ValueError("手数料は 0 以上 1% 未満 (率で書く。0.05% は 0.0005)")
        if self.paper.order_latency_ms < 0 or self.paper.hedge_latency_ms < 0:
            raise ValueError("遅れは 0 以上")


def _build(cls, raw: dict, where: str):
    known = {f.name for f in fields(cls)}
    unknown = set(raw) - known
    if unknown:
        raise ValueError(f"{where}: 知らない項目 {', '.join(sorted(unknown))}")
    return cls(**raw)


def from_dict(raw: dict) -> Config:
    raw = dict(raw)
    fees = _build(Fees, raw.pop("fees", {}), "[fees]")
    paper = _build(PaperParams, raw.pop("paper", {}), "[paper]")
    for k in ("remain_checkpoints_min", "exclude", "markets", "hl_dexes"):
        if k in raw:
            raw[k] = tuple(raw[k])
    cfg = replace(_build(Config, raw, "gap-paradex.toml"), fees=fees, paper=paper)
    cfg.validate()
    return cfg


def load_config(path: str | Path) -> Config:
    """gap-paradex の設定。ヘッジ先は Hyperliquid だけ (日本の居住者は Binance を使えないので、live にできない)"""
    cfg = from_dict({"hedge": HYPERLIQUID, **tomllib.loads(Path(path).read_text())})
    if cfg.hedge != HYPERLIQUID:
        raise ValueError('gap-paradex の hedge は "hyperliquid" だけ')
    if cfg.hl_dexes:
        raise ValueError("gap-paradex は標準の perp だけ (hl_dexes は使えない)")
    if cfg.requote != GRID or cfg.compare or cfg.usual_hours:
        raise ValueError("gap-paradex では requote・compare・usual_hours は使えない")
    return cfg
