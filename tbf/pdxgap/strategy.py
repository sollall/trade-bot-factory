"""
戦略: Paradex に Binance から離した指値を置き、刺さったら Binance でヘッジし、Paradex の指値で閉じる。
paper と live で同じコード。注文は Broker (tbf/pdxgap/broker.py) にだけ頼む。合意仕様は
docs/strategy-reviews/sr-20261221-paradex-gap.md の「合意仕様」(入口・出口・費用)。

- 入口: grid_sec ごとの格子 g で、g より前に受け取った Binance の最後の約定値 B (Paradex の単位) から、買い B(1-gap) を刻みで切り下げ、
  売り B(1+gap) を切り上げて、片側 order_usd ぶんの指値を置き直す。Binance の値段が古い・取引が STANDARD でない・別物の銘柄・
  未決済の合計が max_open_usd 以上、のときは置かない (置いていたら取り消す)。
- 最初の約定で、その銘柄の入口を両側とも取り消す (約定の時刻から遅れて効く)。閉じ終わるまで (Paradex と Binance の持ち高が
  どちらも 0) その銘柄は止める。
- max_open_usd は約定のたびに見る。届いたら全銘柄の入口を取り消し、超える分の入口の約定は作らない (Broker の entry_room)。
- ヘッジ: Paradex の持ち高 × ratio を Binance の刻みに丸めた量と反対の持ち高になるよう、差を Binance の成行で埋める
  (約定の時刻から遅れて約定)。失敗したら 1 秒後に取り直す。
- 出口: 最初の約定の 1 秒後から、格子ごとに B ちょうど (売りは切り上げ・買いは切り下げ) に反対向きの post-only の指値。
  閉じた分だけヘッジを解く (上と同じ「差を埋める」)。
- 15 分・1 時間・24 時間 (remain_checkpoints_min) の残りを記録。max_hold_hours で閉じきれない分は印を付け、
  after_max_hold = "keep" なら指値を続け、"market" なら Paradex の板を食って閉じる。
- 損益: 両取引所の約定の現金の出入り - 手数料 + 資金調達。Paradex の資金調達は funding index の差 × 持ち高。
  Binance は premiumIndex の nextFundingTime が進んだら、その前に取った行の lastFundingRate と mark、そのときのヘッジの量で精算する。
  前に取った行が古い (止まっていた・取れなかった) と率が分からないので、精算の回数を数えて印を付ける (損益には入れない)。
- ヘッジの値段が分からない (表示数量を超えた分の評価に約定が無い) 取得は、損益の通算から外して別に数える。
- 設定の hedge = "hyperliquid" なら、上の Binance を Hyperliquid に読み替える (基準は板の仲値。資金調達は毎時)。欄の名前 bn_* は
  「ヘッジ先」の意味でそのまま使う。このとき Binance の値段は比較の記録にだけ使う (shadow)。
- 閉じた取得は、状態に書いてから episodes.jsonl に足す (落ちても、次の起動で足し直す。ID で二重に足さない)。
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field

from tbf.pdxgap import sbe
from tbf.pdxgap.account import PaperAccount, open_pnl
from tbf.pdxgap.book import ceil_to, floor_to
from tbf.pdxgap.broker import Broker, Fill, HedgeFill
from tbf.pdxgap.config import MARKET, Config
from tbf.pdxgap.market import (
    BUY,
    SELL,
    Counters,
    MarketData,
    MarketInfo,
    Scheduler,
    side_name,
)

ENTRY_BUY, ENTRY_SELL, EXIT = "entry_buy", "entry_sell", "exit"
EXIT_AFTER_MS = 1000       # 最初の約定からこれだけ経ってから出口を置く (ヘッジが付くのを待つ)
HEDGE_RETRY_MS = 1000
SHADOW_MAX_AGE_MS = 5000   # 比較用の Binance の気配がこれより古ければ比べない
GAP_REF_MAX_AGE_MS = 120_000  # 残りの乖離を出すときに使う Binance の最後の約定の古さの上限
HISTORY_KEEP = 30          # 終わったポジションの表に出す件数
FILLS_KEEP = 200           # 1 回の取得で残す約定の行数 (多すぎる分は数だけ)
GAP_WINDOW_MS = 60_000     # 「直近 1 分の最大乖離」の窓 (Grafana 用。刺さらない間も Binance との差が見えるように)
PREMIUM_FRESH_MS = 120_000  # Binance の精算を、前に取った行の率で数えてよい間隔 (これより空いたら率が分からない)


@dataclass
class Episode:
    """1 回の取得 (最初の約定から、両取引所の持ち高が 0 に戻るまで)"""

    id: str
    market: str
    side: int                 # 最初の約定の向き
    t1: int                   # 最初の約定の時刻 (取引所の時刻、ms)
    entry_px: float
    ref_at_entry: float | None
    ahead_at_entry: float | None = None   # 最初の約定の指値が効いた時点の先客の量 (記録だけ)
    pdx_pos: float = 0.0      # Paradex の持ち高 (枚、買いが正)
    bn_pos: float = 0.0       # Binance の持ち高 (Binance の枚)
    bn_pending: float = 0.0   # 出したが結果を待っているヘッジ (向きつき)
    cash: float = 0.0         # 約定の現金の出入り (USD)
    fees: float = 0.0
    funding_pdx: float = 0.0
    funding_bn: float = 0.0
    bn_funding_unknown: int = 0   # 率が分からなかった Binance の精算の回数
    max_usd: float = 0.0      # Paradex の持ち高の最大額
    entry_qty: float = 0.0
    entry_usd: float = 0.0
    exit_qty: float = 0.0
    hedge_over_qty: float = 0.0
    hedge_unknown_qty: float = 0.0
    late_fills: int = 0
    last_pidx: float | None = None
    bn_next_funding: int | None = None
    bn_prev_rate: float | None = None
    bn_prev_mark: float | None = None
    bn_prev_poll: int | None = None
    bn_pos_polled: float = 0.0
    remain: dict = field(default_factory=dict)   # 分 -> その時点の Paradex の持ち高
    flags: list = field(default_factory=list)
    fills: list = field(default_factory=list)
    taking_until: int = 0
    n_fills: int = 0
    hedge_cash: float = 0.0   # cash のうちヘッジの分
    hedge_fees: float = 0.0
    usual_at_entry: float | None = None      # 入ったときの、ふだんのずれ (dexgap)
    # 比較の記録 (売買と損益には使わない): 同じヘッジを同じ時刻に Binance でしていたら
    alt_ref: float | None = None
    alt_cash: float = 0.0
    alt_fees: float = 0.0
    alt_missing: int = 0      # Binance の値段が無くて比べられなかったヘッジの数

    def flag(self, f: str) -> None:
        if f not in self.flags:
            self.flags.append(f)

    def pnl(self) -> float:
        return self.cash - self.fees + self.funding_pdx + self.funding_bn


@dataclass
class Totals:
    episodes: int = 0
    pnl: float = 0.0             # 値段の分からないヘッジがあった取得は入れない
    fees: float = 0.0
    funding: float = 0.0
    entry_usd: float = 0.0
    wins: int = 0
    excluded_unknown: int = 0    # 損益から外した取得 (ヘッジの値段が分からない)
    late_fills: int = 0          # 指値が閉じたあとに届いた約定 (時刻は効いていた間なので数えた)
    late_fill_usd: float = 0.0
    orphan_fills: int = 0        # 取得が閉じたあとに届いた出口の約定 (数えない)
    orphan_fill_usd: float = 0.0
    gaps: int = 0                # 約定のチャンネルの欠損区間の数
    gap_sec: float = 0.0
    # 上のうち、標準の perp でない銘柄 (株・商品など。名前が "xyz:GOLD" の形) の分
    other_episodes: int = 0
    other_pnl: float = 0.0
    other_excluded: int = 0


class Engine:
    maker_venue = "paradex"
    maker_label = "Paradex"
    bot = "gap-paradex"         # Grafana での名前
    on_hedge_bbo = None     # ヘッジ先の最良気配を受ける関数 (要る bot だけ)
    paper_account = True    # 比較用の仮想口座をここで持つ (gap-aster・gap-hyperliquid は自分で付ける)

    def __init__(
        self, cfg: Config, md: MarketData, broker: Broker, sched: Scheduler,
        on_change: Callable[[], None] = lambda: None, on_episode: Callable[[dict], None] = lambda r: None,
        on_fill_log: Callable[[dict], None] = lambda r: None, log: Callable[[str], None] = lambda s: None,
        on_gap: Callable[[dict], None] = lambda r: None, written_ids: set[str] | None = None,
        shadow: MarketData | None = None,
    ) -> None:
        self.cfg, self.md, self.broker, self.sched = cfg, md, broker, sched
        self.on_change, self.on_episode, self.on_fill_log, self.log, self.on_gap = on_change, on_episode, on_fill_log, log, on_gap
        self.shadow = shadow                            # 比較に使う Binance の値段 (hedge = "hyperliquid" のとき)
        self.shadow_infos: dict[str, MarketInfo] = {}
        self.markets: dict[str, MarketInfo] = {}
        self.excluded: dict[str, str] = {}       # 銘柄 -> 外した理由
        self.episodes: dict[str, Episode] = {}
        self.placed: dict[tuple[str, str], tuple[int, float, float]] = {}   # (銘柄, 役目) -> (向き, 値段, 数量) 置いているもの
        self.totals = Totals()
        self.gone: set[str] = set()
        self.account = PaperAccount(sched.now) if self.paper_account and cfg.mode == "paper" else None
        self.counters = Counters()
        self.history: deque[dict] = deque(maxlen=HISTORY_KEEP)  # 最近閉じた取得 (表示用。起動時に episodes.jsonl から読む)
        self.outbox: list[dict] = []            # 閉じたが episodes.jsonl にまだ足していない取得
        self.written_ids: set[str] = set(written_ids or ())
        self.gap_since: dict[str, int] = {}     # 銘柄 -> 約定のチャンネルが切れた時刻
        self.last_trade: dict[str, tuple[int, float]] = {}   # 銘柄 -> Paradex の最後の通常約定 (時刻, 値段)
        self._gap_win: dict[str, deque] = {}    # 銘柄 -> (時刻, 上への乖離 bps, 下への乖離 bps) の並び
        self._seq = 0
        self._grid_started = False
        broker.bind(self.on_fill, self.on_hedge, self.on_reject, self.entry_room)

    @property
    def grid_ms(self) -> int:
        return int(self.cfg.grid_sec * 1000)

    # ---- 時計

    def start(self, now: int) -> None:
        """5 秒の格子 (UTC で grid_sec ちょうど) で置き直しを始める"""
        self.sched.now = max(self.sched.now, now)
        if not self._grid_started:
            self._grid_started = True
            self.sched.at((now // self.grid_ms + 1) * self.grid_ms, self._grid)
        for ep in self.episodes.values():
            self._schedule_checkpoints(ep, now)

    def advance(self, now: int) -> None:
        """予定の用事を now まで進める。新しいデータを入れる前に必ず呼ぶ (予定時刻より後のデータを使わないため)"""
        self.sched.advance(now)

    # ---- 銘柄

    def set_markets(self, infos: list[MarketInfo]) -> None:
        new = {i.pdx: i for i in infos if (not self.cfg.markets or i.pdx in self.cfg.markets)}
        # 持ったまま一覧から消えた銘柄 (上場廃止など)。値段も約定も来ないので、購読と評価から外す
        self.gone = {m for m in self.episodes if m not in new}
        # 持ち高のある銘柄は、一覧から消えても情報を残す (閉じるため)
        for m in self.episodes:
            if m not in new and m in self.markets:
                new[m] = self.markets[m]
        self.markets = new
        for m in self.cfg.exclude:
            self.excluded[m] = "exclude"

    def check_ratios(self) -> list[str]:
        """名前は同じでも値段が ratio_bad 以上ずれる組を外す。戻り値: 新しく外した銘柄"""
        out = []
        for m, info in self.markets.items():
            r = self.md.pdx_mark_ratio(info)
            if r is not None and abs(r - 1) > self.cfg.ratio_bad and m not in self.excluded:
                self.excluded[m] = f"ratio {r:.4g}"
                out.append(m)
        return out

    def tradable(self, m: str) -> str | None:
        """入口を置けない理由。置けるなら None"""
        info = self.markets.get(m)
        if info is None:
            return "unknown"
        if m in self.excluded:
            return "excluded"
        if info.trading_mode != "STANDARD":
            return "trading_mode"
        if self.md.pdx_mark_ratio(info) is None:
            return "ratio_unchecked"
        return None

    # ---- 約定のチャンネルの欠損

    def on_trades_down(self, markets: list[str], t: int) -> None:
        """約定のチャンネルが切れた (つなぎ直しの購読が終わるまで欠損)"""
        self.advance(t)
        for m in markets:
            self.md.trades_ok[m] = False
            self.gap_since.setdefault(m, t)

    def on_trades_up(self, markets: list[str], t: int) -> None:
        """約定のチャンネルの購読が終わった。切れていた区間を記録する"""
        self.advance(t)
        for m in markets:
            self.md.trades_ok[m] = True
            a = self.gap_since.pop(m, None)
            if a is not None:
                self.totals.gaps += 1
                self.totals.gap_sec += (t - a) / 1000
                self.counters.add("trade_gaps")
                self.on_gap({"market": m, "from": a, "to": t, "sec": (t - a) / 1000, "open_episode": m in self.episodes})
                if m in self.episodes:
                    self.episodes[m].flag("trade_gap_while_open")

    # ---- 置き直し

    def open_usd(self) -> float:
        tot = 0.0
        for m, ep in self.episodes.items():
            px = self.md.marks.get(m) or ep.entry_px
            tot += abs(ep.pdx_pos) * px
        return tot

    def entry_room(self) -> float:
        """新規 (入口) に使ってよい残りの額"""
        return max(0.0, self.cfg.max_open_usd - self.open_usd())

    def _set(self, info: MarketInfo, role: str, side: int, price: float, qty: float, post_only: bool, at: int) -> None:
        """置く。前と同じ向き・値段・数量なら何もしない (live で注文を無駄に出さない。paper も同じ)"""
        want = (side, price, qty)
        if self.placed.get((info.pdx, role)) == want:
            return
        self.placed[(info.pdx, role)] = want
        self.broker.set_order(info, role, side, price, qty, post_only, at)

    def _cancel(self, m: str, role: str, at: int) -> None:
        if self.placed.pop((m, role), None) is not None:
            self.broker.cancel(m, role, at)

    def _cancel_entries(self, m: str, at: int) -> None:
        self._cancel(m, ENTRY_BUY, at)
        self._cancel(m, ENTRY_SELL, at)

    def _grid(self) -> None:
        g = self.sched.now
        if self.account:
            self.account.observe(self)
        self.sched.at(g + self.grid_ms, self._grid)
        full = self.entry_room() <= 0
        if full:
            self.counters.add("grid_full")
        for m, info in self.markets.items():
            ref = self.md.ref_price(info, g, self.cfg.max_ref_age_sec * 1000)
            self._sample_gap(m, g, ref)
            ep = self.episodes.get(m)
            if ep is not None:
                self._cancel_entries(m, g)
                self._place_exit(info, ep, ref, g)
                continue
            if ref is None or full or self.tradable(m) is not None:
                self._cancel_entries(m, g)
                continue
            self._place_entries(info, ref, g)

    def _quote_refs(self, info: MarketInfo, ref: float, g: int) -> tuple[float, float]:
        """(買いの指値の基準, 売りの指値の基準)"""
        return ref, ref

    def _place_entries(self, info: MarketInfo, ref: float, g: int, roles: tuple[str, ...] = (ENTRY_BUY, ENTRY_SELL)) -> None:
        gap = self.cfg.gap_pct
        low, high = self._quote_refs(info, ref, g)
        for role, side, px in (
            (ENTRY_BUY, BUY, floor_to(low * (1 - gap), info.tick)),
            (ENTRY_SELL, SELL, ceil_to(high * (1 + gap), info.tick)),
        ):
            if role not in roles:
                continue
            qty = floor_to(self.cfg.order_usd / px, info.size_step) if px > 0 else 0.0
            if qty <= 0 or qty * px < info.min_notional:
                self._cancel(info.pdx, role, g)
                self.counters.add("entry_too_small")
                continue
            mark = self.md.marks.get(info.pdx)
            if mark and info.band is not None and abs(px / mark - 1) > info.band:
                # Paradex の値幅制限の外。live では断られるかもしれない (未確認)。paper では置いて数える
                self.counters.add("entry_outside_band")
            self._set(info, role, side, px, qty, True, g)

    def _place_exit(self, info: MarketInfo, ep: Episode, ref: float | None, g: int) -> None:
        if abs(ep.pdx_pos) < info.size_step / 2 or g < ep.t1 + EXIT_AFTER_MS or g < ep.taking_until:
            self._cancel(info.pdx, EXIT, g)
            return
        if ref is None:
            # 基準が古い: 前の指値はそのまま (取り消しても置き直せない)
            self.counters.add("exit_no_ref")
            return
        side = SELL if ep.pdx_pos > 0 else BUY
        low, high = self._quote_refs(info, ref, g)
        px = ceil_to(high, info.tick) if side == SELL else floor_to(low, info.tick)
        book = self.md.book(info.pdx)
        if self.cfg.exit_inside and book.ok:
            bid, ask = book.best_bid(), book.best_ask()
            if side == SELL and bid is not None and bid >= px:
                px = floor_to(bid, info.tick) + info.tick
            elif side == BUY and ask is not None and ask <= px:
                px = ceil_to(ask, info.tick) - info.tick
            px = round(px, 12)
        qty = floor_to(abs(ep.pdx_pos), info.size_step)
        if qty <= 0:
            return
        self._set(info, EXIT, side, px, qty, True, g)

    # ---- 約定

    def _new_episode(self, f: Fill) -> Episode:
        self._seq += 1
        info = self.markets[f.market]
        ref = self.md.ref_price(info, self.sched.now, self.cfg.max_ref_age_sec * 1000)
        ep = Episode(
            id=f"{time.strftime('%Y%m%dT%H%M%S', time.gmtime(f.t / 1000))}-{f.market}-{self._seq}",
            market=f.market, side=f.side, t1=f.t, entry_px=f.px, ref_at_entry=ref, ahead_at_entry=f.ahead,
            last_pidx=self.md.pdx_funding_index.get(f.market),
        )
        if ep.last_pidx is None:
            ep.flag("pdx_funding_unknown_at_entry")
        alt = self.shadow_infos.get(f.market)
        if self.shadow is not None and alt is not None:
            ep.alt_ref = self.shadow.ref_price(alt, self.sched.now, self.cfg.max_ref_age_sec * 1000)
        self._seed_bn_funding(ep, info)
        self.episodes[f.market] = ep
        self._cancel_entries(f.market, f.t)
        self._schedule_checkpoints(ep, self.sched.now)
        self.log(f"{f.market}: 刺さった {side_name(f.side)} {f.qty:g} @ {f.px:g} (基準 {ref if ref is None else f'{ref:g}'})")
        return ep

    def _seed_bn_funding(self, ep: Episode, info: MarketInfo) -> None:
        p = self.md.bn_premium.get(info.bn)
        if p and p.get("nextFundingTime"):
            ep.bn_next_funding = int(p["nextFundingTime"])
            ep.bn_prev_rate = float(p.get("lastFundingRate") or 0)
            ep.bn_prev_mark = float(p.get("markPrice") or 0)
            ep.bn_prev_poll = int(p.get("_polled") or 0) or None

    def _schedule_checkpoints(self, ep: Episode, now: int) -> None:
        for mins in self.cfg.remain_checkpoints_min:
            key = f"{mins:g}"
            if key not in ep.remain:
                self.sched.at(max(now, ep.t1 + int(mins * 60_000)), self._checkpoint, ep.id, key)
        if "max_hold" not in ep.flags:
            self.sched.at(max(now, ep.t1 + int(self.cfg.max_hold_hours * 3_600_000)), self._max_hold, ep.id)

    def on_fill(self, f: Fill) -> None:
        info = self.markets.get(f.market)
        if info is None:
            self.counters.add("fill_unknown_market")
            return
        if f.late:
            self.totals.late_fills += 1
            self.totals.late_fill_usd += f.qty * f.px
        ep = self.episodes.get(f.market)
        if ep is None:
            if f.role not in (ENTRY_BUY, ENTRY_SELL):
                # 取得が閉じたあとに届いた出口の約定 (持ち高が無いので数えない)
                self.counters.add("fill_without_episode")
                self.totals.orphan_fills += 1
                self.totals.orphan_fill_usd += f.qty * f.px
                return
            ep = self._new_episode(f)
        if f.late:
            ep.late_fills += 1
            ep.flag("late_fill")
        ep.pdx_pos = round(ep.pdx_pos + f.side * f.qty, 12)
        ep.cash -= f.side * f.qty * f.px
        ep.fees += f.qty * f.px * f.fee_rate
        if f.role in (ENTRY_BUY, ENTRY_SELL):
            ep.entry_qty += f.qty
            ep.entry_usd += f.qty * f.px
        else:
            ep.exit_qty += f.qty
        ep.max_usd = max(ep.max_usd, abs(ep.pdx_pos) * f.px)
        ep.n_fills += 1
        row = {"t": f.t, "venue": self.maker_venue, "role": f.role, "side": side_name(f.side), "qty": f.qty, "px": f.px,
               "fee_rate": f.fee_rate, "ahead": f.ahead, "late": f.late}
        if len(ep.fills) < FILLS_KEEP:
            ep.fills.append(row)
        self.on_fill_log({"episode": ep.id, "market": f.market, **row})
        self.counters.add(f"fills_{f.role}")
        if self.entry_room() <= 0:
            # 全体の上限に届いた: 全銘柄の入口をこの約定の時刻で取り消す (超える分の約定は Broker が作らない)
            self.counters.add("max_open_reached")
            for m in list(self.markets):
                self._cancel_entries(m, f.t)
        self._rehedge(f.market, f.t)
        self._maybe_done(f.market)
        self._commit()

    def _rehedge(self, m: str, at: int) -> None:
        ep, info = self.episodes.get(m), self.markets.get(m)
        if ep is None or info is None:
            return
        target = -round(ep.pdx_pos * info.ratio / info.bn_step) * info.bn_step
        diff = round(target - (ep.bn_pos + ep.bn_pending), 12)
        if abs(diff) < info.bn_step / 2:
            return
        side = BUY if diff > 0 else SELL
        ep.bn_pending = round(ep.bn_pending + diff, 12)
        self.broker.hedge(info, side, abs(diff), at)

    def _retry_hedge(self, m: str) -> None:
        self._rehedge(m, self.sched.now)

    def on_hedge(self, h: HedgeFill) -> None:
        ep = self.episodes.get(h.market)
        if ep is None:
            self.counters.add("hedge_without_episode")
            return
        ep.bn_pending = round(ep.bn_pending - h.side * h.qty, 12)
        if not h.ok:
            ep.flag("hedge_retried")
            self.counters.add("hedge_failed")
            self.sched.at(self.sched.now + HEDGE_RETRY_MS, self._retry_hedge, h.market)
            self._commit()
            return
        ep.bn_pos = round(ep.bn_pos + h.side * h.qty, 12)
        ep.cash -= h.side * h.qty * h.px
        ep.fees += h.qty * h.px * h.fee_rate
        ep.hedge_cash -= h.side * h.qty * h.px
        ep.hedge_fees += h.qty * h.px * h.fee_rate
        if h.over:
            ep.hedge_over_qty += h.qty
            ep.flag("hedge_over_display")
        if h.unknown:
            ep.hedge_unknown_qty += h.qty
            ep.flag("hedge_price_unknown")
        row = {"t": h.t, "venue": self.cfg.hedge, "role": "hedge", "side": side_name(h.side), "qty": h.qty, "px": h.px,
               "fee_rate": h.fee_rate, "over": h.over, "unknown": h.unknown}
        if self.shadow is not None:
            row["alt_px"] = self._shadow_hedge(ep, h)
        if len(ep.fills) < FILLS_KEEP:
            ep.fills.append(row)
        self.on_fill_log({"episode": ep.id, "market": h.market, **row})
        self._rehedge(h.market, self.sched.now)
        self._maybe_done(h.market)
        self._commit()

    def _shadow_hedge(self, ep: Episode, h: HedgeFill) -> float | None:
        """同じ量・同じ時刻に Binance の最良気配でヘッジしていたら、を記録する。戻り値: その値段 (ヘッジ先の単位)"""
        info, alt = self.markets[h.market], self.shadow_infos.get(h.market)
        try:
            q = self.shadow.bn_quote_at(alt.bn, h.t) if alt else None
        except (KeyError, TypeError, ValueError, AttributeError):   # 比較用の壊れた気配で売買を止めない
            q = None
        if q is None or h.t - q.t > SHADOW_MAX_AGE_MS:
            ep.alt_missing += 1
            return None
        px = (q.ask if h.side == BUY else q.bid) * alt.ratio / info.ratio
        ep.alt_cash -= h.side * h.qty * px
        ep.alt_fees += h.qty * px * self.cfg.fees.bn_taker
        return px

    def on_reject(self, m: str, role: str, why: str) -> None:
        # post-only で断られた: 置いていないことにして次の格子を待つ
        self.placed.pop((m, role), None)
        self.counters.add(f"reject_{role}_{why}")

    def _maybe_done(self, m: str) -> None:
        ep, info = self.episodes.get(m), self.markets.get(m)
        if ep is None or info is None:
            return
        if abs(ep.pdx_pos) >= info.size_step / 2 or abs(ep.bn_pos) >= info.bn_step / 2 or abs(ep.bn_pending) > 1e-12:
            return
        del self.episodes[m]
        self._cancel(m, EXIT, self.sched.now)
        rec = self.episode_record(ep, closed_at=self.sched.now)
        t = self.totals
        t.episodes += 1
        t.fees += ep.fees
        t.funding += ep.funding_pdx + ep.funding_bn
        t.entry_usd += ep.entry_usd
        other = ":" in m
        t.other_episodes += other
        if rec["pnl_excluded"]:
            t.excluded_unknown += 1
            t.other_excluded += other
        else:
            t.pnl += rec["pnl"]
            t.other_pnl += rec["pnl"] if other else 0.0
            t.wins += 1 if rec["pnl"] > 0 else 0
        self.outbox.append(rec)
        self.log(
            f"{m}: 閉じた。損益 {rec['pnl']:+.2f} USD (手数料 {ep.fees:.2f}、資金調達 {ep.funding_pdx + ep.funding_bn:+.2f})、"
            f"{rec['hold_sec']:.0f} 秒{' (ヘッジの値段が分からない分があるので通算から外す)' if rec['pnl_excluded'] else ''}"
        )

    def _commit(self) -> None:
        """状態を書いてから、閉じた取得を episodes.jsonl に足す。足す前に落ちても、状態の outbox から次の起動で足し直す"""
        if self.account:
            self.account.observe(self)
        self.on_change()
        if not self.outbox:
            return
        for rec in self.outbox:
            if rec["id"] not in self.written_ids:
                self.on_episode(rec)
                self.history.append(rec)
                self.written_ids.add(rec["id"])
        self.outbox.clear()
        self.on_change()

    def episode_record(self, ep: Episode, closed_at: int | None = None) -> dict:
        d = asdict(ep)
        d["side"] = side_name(ep.side)
        d["pnl"] = ep.pnl()
        d["pnl_excluded"] = ep.hedge_unknown_qty > 0
        d["closed_at"] = closed_at
        d["hedge_venue"] = self.cfg.hedge
        # プラスなら Binance でヘッジした方が良かった (USD。手数料込み、資金調達は両方とも含めない)
        d["alt_diff"] = (ep.alt_cash - ep.alt_fees) - (ep.hedge_cash - ep.hedge_fees) if self.shadow is not None and not ep.alt_missing else None
        d["hold_sec"] = ((closed_at or self.sched.now) - ep.t1) / 1000
        return d

    # ---- 時点の記録・持ちすぎ

    def _checkpoint(self, ep_id: str, key: str) -> None:
        ep = next((e for e in self.episodes.values() if e.id == ep_id), None)
        if ep is None or key in ep.remain:
            return
        ep.remain[key] = ep.pdx_pos
        if abs(ep.pdx_pos) > 0:
            self.log(f"{ep.market}: {key} 分の時点の残り {ep.pdx_pos:g}")
        self._commit()

    def _max_hold(self, ep_id: str) -> None:
        ep = next((e for e in self.episodes.values() if e.id == ep_id), None)
        if ep is None or "max_hold" in ep.flags:
            return
        ep.flag("max_hold")
        info = self.markets[ep.market]
        self.counters.add("max_hold")
        now = self.sched.now
        if abs(ep.pdx_pos) >= info.size_step / 2 and self.cfg.after_max_hold == MARKET:
            self._cancel(ep.market, EXIT, now)
            ep.taking_until = now + 3 * self.cfg.paper.order_latency_ms + 1
            side = SELL if ep.pdx_pos > 0 else BUY
            self.broker.take(info, side, floor_to(abs(ep.pdx_pos), info.size_step), now)
            self.log(f"{ep.market}: {self.cfg.max_hold_hours:g} 時間で閉じきれない {ep.pdx_pos:g} を板で閉じる")
        else:
            self.log(f"{ep.market}: {self.cfg.max_hold_hours:g} 時間で閉じきれない {ep.pdx_pos:g} (指値を続ける)")
        self._commit()

    # ---- 資金調達

    def on_pdx_funding(self, m: str, index: float) -> None:
        self.md.pdx_funding_index[m] = index
        ep = self.episodes.get(m)
        if ep is None:
            return
        if ep.last_pidx is not None and abs(ep.pdx_pos) > 0:
            # 買いの持ち高は index が上がると払う
            ep.funding_pdx += -ep.pdx_pos * (index - ep.last_pidx)
        ep.last_pidx = index

    def on_bn_premium(self, rows: list[dict], now: int) -> None:
        """premiumIndex を取った (now = 受け取った時刻)。精算があった銘柄は、前に取った行の率で精算する"""
        by = {r["symbol"]: {**r, "_polled": now} for r in rows if "symbol" in r}
        self.md.bn_premium.update(by)
        for m, ep in self.episodes.items():
            info = self.markets.get(m)
            r = by.get(info.bn) if info else None
            if r is None:
                continue
            nft = int(r.get("nextFundingTime") or 0)
            if ep.bn_next_funding is not None and nft > ep.bn_next_funding:
                # 精算があった。前に取った行が新しければ、その率・mark と、そのときのヘッジの量で精算する
                interval = self.md.bn_funding_interval.get(info.bn)
                n = max(1, round((nft - ep.bn_next_funding) / interval)) if interval else None
                fresh = ep.bn_prev_poll is not None and now - ep.bn_prev_poll <= PREMIUM_FRESH_MS and ep.bn_prev_rate is not None
                if fresh and n in (1, None):
                    self.md.bn_funding_interval[info.bn] = nft - ep.bn_next_funding
                    # 買いの持ち高は率がプラスなら払う
                    ep.funding_bn += -ep.bn_pos_polled * (ep.bn_prev_mark or 0) * ep.bn_prev_rate
                    if ep.bn_pos_polled != ep.bn_pos:
                        ep.flag("bn_funding_position_changed")
                else:
                    # 止まっていた・取れなかった: 率が分からない。回数だけ数える (間隔が分からなければ 1 回以上)
                    cnt = n or 1
                    if abs(ep.bn_pos_polled) > 0 or abs(ep.bn_pos) > 0:
                        ep.bn_funding_unknown += cnt
                        ep.flag("bn_funding_rate_unknown")
            if nft:
                ep.bn_next_funding = nft
            ep.bn_prev_rate = float(r.get("lastFundingRate") or 0)
            ep.bn_prev_mark = float(r.get("markPrice") or 0)
            ep.bn_prev_poll = now
            ep.bn_pos_polled = ep.bn_pos
        self._commit()

    # ---- Paradex の WebSocket (解読済みのフレーム)

    def on_pdx_frame(self, d: dict, now: int) -> str | None:
        """戻り値: 板の連番が欠けた銘柄 (呼び出し側が購読し直す)"""
        self.advance(now)
        tid = d.get("tid")
        if tid == sbe.BOOK:
            b = self.md.book(d["m"])
            if d["pkg"] == 0:
                b.snapshot(d["bids"], d["asks"], d["seq"], now)
            elif not b.delta(d["bids"], d["asks"], d["seq"], now):
                self.counters.add("book_seq_gaps")
                return d["m"]
        elif tid == sbe.TRADE:
            self.counters.add("pdx_trades")
            if d["type"] == "FILL":
                self.last_trade[d["m"]] = (d["created"], d["px"])
                info = self.markets.get(d["m"])
                if info is not None:
                    self._sample_gap(d["m"], now, self.md.ref_price(info, now, self.cfg.max_ref_age_sec * 1000), trade_only=True)
            self.broker.on_pdx_trade(d["m"], d["created"], d["side"], d["px"], d["sz"], d["type"], d.get("id"))
        elif tid == sbe.SUMMARY:
            self.md.marks[d["m"]] = d["mark"]
            self.md.mark_times[d["m"]] = now
        elif tid == sbe.FUNDING:
            self.on_pdx_funding(d["m"], d["index"])
        return None

    def on_bn_quote_raw(self, sym: str, t: int, raw: str) -> None:
        self.advance(t)
        self.md.set_bn_quote_raw(sym, t, raw)

    def on_hedge_book(self, sym: str, t: int, bids: list, asks: list) -> None:
        self.advance(t)
        self.md.set_hedge_book(sym, t, bids, asks)

    def on_shadow_quote_raw(self, sym: str, t: int, raw: str) -> None:
        self.advance(t)
        self.shadow.set_bn_quote_raw(sym, t, raw)

    def on_shadow_trade(self, sym: str, t: int, t_trade: int, px: float) -> None:
        self.advance(t)
        self.shadow.add_bn_trade(sym, t, t_trade, px)

    def on_bn_trade(self, sym: str, t: int, t_trade: int, px: float) -> None:
        self.advance(t)
        self.md.add_bn_trade(sym, t, t_trade, px)

    # ---- Binance との差 (見るため。売買の判断には使わない)

    def market_gaps(self, m: str, now: int) -> dict[str, float]:
        """Paradex の最良買い・最良売り・最後の通常約定 (1 分以内) の、Binance の基準 (最後の約定値 × ratio) からの乖離 (bps)。
        基準が古い・板が無いものは出さない"""
        info = self.markets.get(m)
        if info is None:
            return {}
        ref = self.md.ref_price(info, now, self.cfg.max_ref_age_sec * 1000)
        if not ref:
            return {}
        out = {}
        b = self.md.books.get(m)
        if b is not None and b.ok:
            bb, ba = b.best_bid(), b.best_ask()
            if bb is not None:
                out["best_bid"] = (bb / ref - 1) * 1e4
            if ba is not None:
                out["best_ask"] = (ba / ref - 1) * 1e4
        lt = self.last_trade.get(m)
        if lt is not None and now - lt[0] <= GAP_WINDOW_MS:
            out["last_trade"] = (lt[1] / ref - 1) * 1e4
        return out

    def _sample_gap(self, m: str, now: int, ref: float | None, trade_only: bool = False) -> None:
        if not ref:
            return
        g = self.market_gaps(m, now)
        if trade_only:
            g = {k: v for k, v in g.items() if k == "last_trade"}
        # 上への乖離 = Paradex の買いか約定が Binance より上 (売りの指値に届く側)、下 = 売りか約定が下 (買いの指値に届く側)
        ups = [v for k, v in g.items() if k in ("best_bid", "last_trade")]
        downs = [v for k, v in g.items() if k in ("best_ask", "last_trade")]
        if not ups and not downs:
            return
        w = self._gap_win.get(m)
        if w is None:
            w = self._gap_win[m] = deque()
        w.append((now, max(ups) if ups else None, min(downs) if downs else None))
        while w and w[0][0] < now - GAP_WINDOW_MS:
            w.popleft()

    def gap_extremes(self, m: str, now: int) -> dict[str, float]:
        """直近 1 分の、上への最大の乖離 (up) と下への最大の乖離 (down、負の値) (bps)"""
        w = [x for x in self._gap_win.get(m, ()) if x[0] >= now - GAP_WINDOW_MS]
        out = {}
        ups = [u for _, u, _ in w if u is not None]
        downs = [d for _, _, d in w if d is not None]
        if ups:
            out["up"] = max(ups)
        if downs:
            out["down"] = min(downs)
        return out

    def order_distances(self, now: int) -> list[tuple[str, str, float]]:
        """置いている入口の指値まで、Paradex の値段があとどれだけ動けば届くか (bps)。買いは最良買いから、売りは最良売りから"""
        out = []
        for o in self.broker.open_orders():
            if not o["role"].startswith("entry"):
                continue
            b = self.md.books.get(o["market"])
            if b is None or not b.ok:
                continue
            if o["side"] == BUY and b.best_bid():
                out.append((o["market"], "buy", (b.best_bid() / o["price"] - 1) * 1e4))
            elif o["side"] == SELL and b.best_ask():
                out.append((o["market"], "sell", (o["price"] / b.best_ask() - 1) * 1e4))
        return out

    # ---- 見るため

    def _ref_factor(self, m: str) -> float:
        """指値の基準 ÷ ヘッジ先の値段"""
        return 1.0

    def remaining_gap(self, ep: Episode, now: int) -> dict[str, float]:
        """建てた取得が閉じられるまでに、あとどれだけ乖離が縮む必要があるか (Binance の基準に対する比率。0 以下なら縮みきっている)。
        mark = 指値を置いた市場のマーク、book = 閉じる側の最良気配 (買い持ちなら最良買い)。板が薄いと book だけ大きく残る。
        基準は出口の指値と同じ。表示用なので、売買 (max_ref_age_sec) より古いものまで使う"""
        info = self.markets.get(ep.market)
        ref = self.md.ref_price(info, now, GAP_REF_MAX_AGE_MS) if info and ep.market not in self.gone else None
        if not ref or not ep.pdx_pos:
            return {}
        ref *= self._ref_factor(ep.market)
        side = 1 if ep.pdx_pos > 0 else -1
        b = self.md.books.get(ep.market)
        quote = (b.best_bid() if side > 0 else b.best_ask()) if b is not None and b.ok else None
        return {k: side * (1 - px / ref) for k, px in (("mark", self.md.marks.get(ep.market)), ("book", quote)) if px}

    def left_out(self, ep: Episode) -> bool:
        """口座の評価に入れない取得: 閉じても損益の通算に入らないもの、上場廃止で値段がもう付かないもの。
        待てば値段が戻るもの (配信の遅れなど) は含めない"""
        return ep.hedge_unknown_qty > 0 or ep.market in self.gone

    def account_mark(self, ep: Episode, now: int) -> float | None:
        return open_pnl(self, ep, now)

    def unrealized(self, ep: Episode) -> float | None:
        """いまの値段で両方を閉じたとしたら (手数料と滑りは入れない)"""
        info = self.markets.get(ep.market)
        mark = self.md.marks.get(ep.market)
        q = self.md.bn_quote(info.bn) if info else None
        if mark is None or q is None:
            return None
        return ep.pnl() + ep.pdx_pos * mark + ep.bn_pos * (q.bid + q.ask) / 2

    # ---- 状態 (再起動しても続く)

    def snapshot(self) -> dict:
        return {
            "episodes": {m: asdict(ep) for m, ep in self.episodes.items()},
            "markets": {m: asdict(self.markets[m]) for m in self.episodes if m in self.markets},
            "totals": asdict(self.totals),
            "outbox": list(self.outbox),
            "seq": self._seq,
            "hedge": self.cfg.hedge,
            **({"paper_account": self.account.snapshot()} if self.account else {}),
        }

    def restore(self, data: dict) -> None:
        was = data.get("hedge", "binance")
        if data and was != self.cfg.hedge:
            raise SystemExit(f"この状態は {was} でヘッジしたもの。{self.cfg.hedge} では続けられない (--state で別の場所にする)")
        self.totals = Totals(**data.get("totals", {}))
        if self.account:
            self.account = PaperAccount(self.sched.now, data.get("paper_account"))
        self._seq = int(data.get("seq", 0))
        self.outbox = list(data.get("outbox", []))
        for m, raw in data.get("markets", {}).items():
            self.markets.setdefault(m, MarketInfo(**raw))
        for m, raw in data.get("episodes", {}).items():
            ep = Episode(**raw)
            if ep.id in self.written_ids:
                # episodes.jsonl には閉じた記録があるのに、状態を書く前に落ちていた: 閉じたものとして扱う
                self.log(f"{m}: {ep.id} は閉じた記録があるので、続きにしない")
                continue
            # 出したまま結果を見ていないヘッジは、paper では落ちたときに消えている。持ち高から出し直す
            if abs(ep.bn_pending) > 0:
                ep.flag("restart_pending_hedge_dropped")
                ep.bn_pending = 0.0
            ep.flag("restarted")
            ep.taking_until = 0
            # 止まっていた間の Binance の精算は、前に取った行が古いので率が分からない扱いになる
            self.episodes[m] = ep
        for m in list(self.episodes):
            self._rehedge(m, self.sched.now)
        self._commit()
