from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Mapping, Optional, Union

from tbf.core.instrument import Fees, Instrument, spot
from tbf.core.types import HOUR, TIMEFRAME_MS, Candle, Fill, FundingPoint, Mode, Position

# 別名 -> 資産に対する目標の持ち高比率 (+ ロング / - ショート)
Targets = dict[str, float]


@dataclass
class Context:
    """戦略に渡される情報"""

    time: int
    # 別名 -> 確定足 (古い順。末尾が直近の確定足。長さは最大 lookback)
    bars: dict[str, list[Candle]]
    # 別名 -> ファンディング履歴 (先物のみ, 古い順)
    funding_history: dict[str, list[FundingPoint]]
    # 別名 -> 持ち高
    holdings: dict[str, Position]
    # 別名 -> 現在の持ち高比率 (資産比, 符号つき)
    weights: dict[str, float]
    cash: float
    equity: float
    params: dict[str, Any]
    # 実行間で永続化される自由領域 (JSON 化可能な値のみ)
    state: dict[str, Any]
    mode: Mode
    instruments: dict[str, Instrument]
    primary: str
    # bot の先物レバレッジ設定 (現物 + 先物ショートで資金を使い切る比率は leverage / (leverage + 1))
    leverage: float = 1.0
    # 前回の戦略実行のあとに約定した気配 (Decision.quotes で出した指値)。気配を出さない bot では常に空
    fills: list[Fill] = field(default_factory=list)
    # 別名 -> 最新価格。Worker では実行時点の値段 (確定足の終値とは限らない)。バックテストでは確定足の終値
    prices: dict[str, float] = field(default_factory=dict)
    # 前回の戦略実行のあとに外から届いた通知 (POST /api/signals/<bot id>。docs/vps.md)。古い順。
    # 1 件は {"id", "time" (受け取った時刻 ms), "symbol" (大文字の通貨名。例 "DOGE"), "data" (届いた本文)}。
    # 渡されるのは 1 回だけ。bot が止まっていた間の通知もまとめて来るので、古いものは戦略の側で捨てる。
    # バックテストでは常に空
    signals: list[dict[str, Any]] = field(default_factory=list)

    def neutral_weight(self) -> float:
        """現物ロング + 先物ショートで資金を使い切るときの片側の比率"""
        return self.leverage / (self.leverage + 1)

    # ---- 複数銘柄用 ----
    def series(self, alias: str) -> list[Candle]:
        return self.bars.get(alias, [])

    def closes_of(self, alias: str) -> list[float]:
        return [c.close for c in self.series(alias)]

    def holding(self, alias: str) -> Position:
        return self.holdings.get(alias, Position())

    def weight(self, alias: str) -> float:
        return self.weights.get(alias, 0.0)

    def funding(self, alias: str) -> list[FundingPoint]:
        return self.funding_history.get(alias, [])

    def funding_apr(self, alias: str, hours: int) -> Optional[float]:
        """直近 hours 時間の平均ファンディングを年率 (%) で。データ不足なら None"""
        fs = [f for f in self.funding(alias) if f.time > self.time - hours * HOUR]
        if not fs or fs[0].time > self.time - hours * HOUR + 2 * HOUR:
            return None
        return sum(f.rate for f in fs) / len(fs) * 24 * 365 * 100

    # ---- 1 銘柄 bot 用 (主銘柄) ----
    @property
    def candles(self) -> list[Candle]:
        return self.series(self.primary)

    @property
    def closes(self) -> list[float]:
        return self.closes_of(self.primary)

    @property
    def position(self) -> Position:
        return self.holding(self.primary)

    @property
    def price(self) -> Optional[float]:
        """主銘柄の最新価格 (無ければ None)"""
        return self.prices.get(self.primary)


@dataclass(frozen=True)
class Quote:
    """次の足 1 本のあいだ板に置いておく指値 (メイカーの気配)。マーケットメイク用。

    目標比率 (weights) と違い、値段と大きさを戦略が決める。約定の判定はフレームワーク側
    (tbf.core.portfolio.quote_fills) で、バックテストと paper で同じ:
      - 次の足の始値がすでに指値を越えていたら置けない (post-only の拒否)
      - 次の足が指値を through_bps だけ突き抜けたら、置いた値段でメイカー約定
    足が終わっても約定しなかった気配は消える (戦略が次の足で出し直す)。
    """

    # 買い指値 / 売り指値。None ならその側は出さない
    bid: Optional[float] = None
    ask: Optional[float] = None
    # 片側 1 回の約定代金 (USD)。数量は notional / 指値
    notional: float = 0.0
    # 約定とみなすのに必要な突き抜け (bps)。0 なら触れただけでは約定とせず、少しでも抜けたら約定
    through_bps: float = 0.0


@dataclass(frozen=True)
class Decision:
    """
    1 銘柄なら target_exposure (主銘柄の資産比率)、複数銘柄なら weights を使う。
    weights に書いていない銘柄は 0 (手仕舞い) とみなす。

    quotes を渡すと「目標比率まで売買」ではなく「次の足のあいだ気配を置く」になる
    (別名 -> Quote。書いていない銘柄は気配なし = 持ち高はそのまま)。weights とは併用できない。
    気配を出せるのはバックテストと paper だけ (本番の指値発注は未実装)。
    """

    target_exposure: Optional[float] = None
    reason: Optional[str] = None
    weights: Optional[Mapping[str, float]] = None
    quotes: Optional[Mapping[str, Quote]] = None


# 戦略は Decision / 数値 (主銘柄の比率) / dict (別名 -> 比率) / None (何もしない) を返す
StrategyResult = Union[Decision, Mapping[str, float], float, int, None]
Strategy = Callable[[Context], StrategyResult]


@dataclass(frozen=True)
class Risk:
    # ピークからの最大ドローダウン (0.2 = 20%)。超えたら停止
    max_drawdown: Optional[float] = 0.25
    # UTC 日次の最大損失率 (日初 equity 比)
    max_daily_loss: Optional[float] = None
    # 連敗数の上限
    max_consecutive_losses: Optional[int] = None
    # 停止時に全ポジションを解消するか
    flatten_on_halt: bool = True
    # False にすると paper では上の上限で止めない (live だけ止める)。バックテストは live と同じに止める
    halt_in_paper: bool = True
    # 日次損失で止まってから、この時間 (時間) が経ったら自動で再開する。None = 人間が再開するまで止まったまま。
    # ドローダウン・連敗・手動・注文エラーの停止と、持ち高が残っている停止は自動では再開しない。
    # 自動の再開は日初だけを数え直す (ピークと連敗数はそのまま。ドローダウンの上限は元のピークから効き続ける)
    daily_loss_resume_hours: Optional[float] = None
    # 自動で再開する回数の上限。使い切った後の日次損失の停止は、人間が再開するまで止まったまま。
    # 回数は人間が再開したときに 0 に戻る (時間が経っても戻らない)。None = 回数の上限なし
    daily_loss_max_resumes: Optional[int] = None

    def __post_init__(self) -> None:
        h = self.daily_loss_resume_hours
        if h is not None and not (math.isfinite(h) and h > 0):
            raise ValueError("daily_loss_resume_hours は正の有限の数にしてください")
        n = self.daily_loss_max_resumes
        if n is not None and not (isinstance(n, int) and not isinstance(n, bool) and n >= 1):
            raise ValueError("daily_loss_max_resumes は 1 以上の整数にしてください")


_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


@dataclass(frozen=True)
class Bot:
    # bots/<id>/ のディレクトリ名と同じにする (a-z, 0-9, _)
    id: str
    timeframe: str
    # 戦略に渡す過去足の本数
    lookback: int
    # バックテスト / ペーパーの初期資金、本番では bot に割り当てる資金 (USD)
    capital: float
    strategy: Strategy
    # 別名 -> 銘柄。1 銘柄の現物 bot なら symbol だけ指定してもよい
    instruments: Mapping[str, Instrument] = field(default_factory=dict)
    symbol: Optional[str] = None
    params: dict[str, Any] = field(default_factory=dict)
    # どの環境にデプロイするか。paper で検証してから "live" を足す
    deploy: tuple[str, ...] = ("paper",)
    risk: Risk = field(default_factory=Risk)
    # 指定すると全銘柄の手数料をこれで上書き (省略時は取引所ごとの既定値)
    fees: Optional[Fees] = None
    # 目標比率との差がこの比率 (対 equity) 未満なら発注しない
    rebalance_threshold: float = 0.01
    # 先物の証拠金に対する目標レバレッジ (= 先物の想定元本 / 証拠金)
    leverage: float = 3.0
    # 先物口座の実効レバレッジが 目標×band を超える / 目標÷band を下回ったら配分し直す
    rebalance_band: float = 1.5
    # 取引所間で資金を移すコスト (1 回あたり)
    transfer_fee_usd: float = 1.0
    # 配分時に手数料ぶん残しておく現金の比率
    cash_buffer: float = 0.005
    description: str = ""
    # 戦略の種類を短い言葉で (順張り・マーケットメイク・価格差 など)。監視の一覧に出て、同じ種類の bot を見分けるのに使う
    category: str = ""
    # 秒。指定すると「高頻度 bot」: 確定足ごとではなく、サーバー内のループで interval 秒ごとに戦略が呼ばれる (docs/vps.md)
    interval: Optional[float] = None
    # 別名 -> 銘柄 を作る関数。指定すると、instruments に無い銘柄も扱える (通知で動く高頻度 bot 用)。
    # 動かすときに見るのは、主銘柄と「いま関係のある銘柄」(持っている・state["watch"] にある・通知が届いた) だけ (tbf/worker/fast.py)。
    # 価格が取れない銘柄は ctx.instruments / ctx.prices に入らない。instruments はバックテストの対象と、主銘柄 (先頭) を決めるのに使う
    any_instrument: Optional[Callable[[str], Instrument]] = None

    def __post_init__(self) -> None:
        if not _ID_RE.match(self.id):
            raise ValueError(f'invalid bot id "{self.id}" (use a-z, 0-9, _)')
        if self.timeframe not in TIMEFRAME_MS:
            raise ValueError(f"{self.id}: timeframe must be one of {list(TIMEFRAME_MS)}")
        if self.lookback < 1:
            raise ValueError(f"{self.id}: lookback must be >= 1")
        if self.capital <= 0:
            raise ValueError(f"{self.id}: capital must be > 0")
        if self.leverage <= 0:
            raise ValueError(f"{self.id}: leverage must be > 0")
        if self.interval is not None and not (math.isfinite(self.interval) and self.interval >= 1):
            # 発注 ID が秒単位なので、同じ秒に 2 回動くと ID が重なる
            raise ValueError(f"{self.id}: interval must be >= 1 (秒)")
        if self.any_instrument is not None and self.interval is None:
            raise ValueError(f"{self.id}: any_instrument を使えるのは高頻度 bot (interval) だけです")
        insts = dict(self.instruments)
        if self.symbol:
            if insts:
                raise ValueError(f"{self.id}: symbol と instruments はどちらか一方だけ指定してください")
            insts = {self.symbol: spot(self.symbol)}
        if not insts:
            raise ValueError(f"{self.id}: instruments (または symbol) を指定してください")
        if self.fees is not None:
            insts = {a: replace(i, fees=self.fees) for a, i in insts.items()}
        object.__setattr__(self, "instruments", insts)
        object.__setattr__(self, "deploy", tuple(self.deploy))
        for d in self.deploy:
            if d not in ("paper", "live"):
                raise ValueError(f'{self.id}: deploy must contain only "paper" / "live"')

    @property
    def primary(self) -> str:
        return next(iter(self.instruments))

    @property
    def venues(self) -> list[str]:
        return list(dict.fromkeys(i.venue for i in self.instruments.values()))

    def instrument(self, alias: str) -> Optional[Instrument]:
        """別名の銘柄。扱わない別名なら None"""
        inst = self.instruments.get(alias)
        if inst is None and self.any_instrument is not None:
            inst = self.any_instrument(alias)
        return inst

    def focused(self, aliases: Iterable[str]) -> "Bot":
        """instruments を主銘柄と aliases だけにした bot (any_instrument の bot 用。ほかの bot はそのまま)"""
        if self.any_instrument is None:
            return self
        names = dict.fromkeys([self.primary, *aliases])
        return self.with_settings(instruments={a: self.instrument(a) for a in names})

    def with_params(self, **overrides: Any) -> "Bot":
        return replace(self, params={**self.params, **overrides}, symbol=None)

    def with_settings(self, **fields_: Any) -> "Bot":
        return replace(self, symbol=None, **fields_)


def normalize_targets(bot: Bot, result: StrategyResult) -> tuple[Optional[Targets], Optional[str]]:
    """戦略の戻り値を {別名: 比率} にそろえる。None は「何もしない」"""
    if result is None:
        return None, None
    reason = None
    if isinstance(result, Decision):
        reason = result.reason
        if result.quotes is not None:
            # 気配を出す回は目標比率を動かさない (normalize_quotes が拾う)
            return None, reason
        if result.weights is not None:
            raw: Mapping[str, float] = result.weights
        elif result.target_exposure is not None:
            raw = {bot.primary: result.target_exposure}
        else:
            return None, reason
    elif isinstance(result, Mapping):
        raw = result
    else:
        raw = {bot.primary: float(result)}

    unknown = set(raw) - set(bot.instruments)
    if unknown:
        raise ValueError(f"{bot.id}: unknown instrument alias {sorted(unknown)}")
    out: Targets = {}
    for alias, inst in bot.instruments.items():
        w = float(raw.get(alias, 0.0))
        if not math.isfinite(w):
            w = 0.0
        # 現物はロングのみ・レバレッジなし
        out[alias] = min(1.0, max(0.0, w)) if inst.kind == "spot" else max(-bot.leverage, min(bot.leverage, w))
    return out, reason


def normalize_quotes(bot: Bot, result: StrategyResult) -> Optional[dict[str, Quote]]:
    """戦略の戻り値から気配を取り出す。気配を出さない戻り値なら None (空 dict は「気配を全部引っ込める」)"""
    if not isinstance(result, Decision) or result.quotes is None:
        return None
    if result.weights is not None or result.target_exposure is not None:
        raise ValueError(f"{bot.id}: quotes と weights / target_exposure は併用できません")
    unknown = set(result.quotes) - set(bot.instruments)
    if unknown:
        raise ValueError(f"{bot.id}: unknown instrument alias {sorted(unknown)}")
    out: dict[str, Quote] = {}
    for alias, q in result.quotes.items():
        if bot.instruments[alias].kind != "perp":
            # 現物は「現金の範囲で買う・持っている分だけ売る」の確認が要る。今は先物だけ
            raise ValueError(f"{bot.id}: 気配 (quotes) を出せるのは先物だけです ({alias})")
        ok = lambda v: v is not None and math.isfinite(v) and v > 0  # noqa: E731
        bid, ask = (q.bid if ok(q.bid) else None), (q.ask if ok(q.ask) else None)
        if not ok(q.notional) or (bid is None and ask is None):
            continue
        if bid is not None and ask is not None and bid >= ask:
            raise ValueError(f"{bot.id}: {alias} の気配が逆転しています (bid {bid} >= ask {ask})")
        through = q.through_bps if math.isfinite(q.through_bps) and q.through_bps > 0 else 0.0
        out[alias] = Quote(bid, ask, float(q.notional), through)
    return out
