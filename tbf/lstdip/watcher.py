"""チェーン 1 本の見張り。1 回の tick = 全プールを読む → 合図 / 買い / 売りを判断 → 記録"""

from __future__ import annotations

import json
import time
from dataclasses import asdict
from typing import Callable, Optional

from tbf.lstdip import engine as e
from tbf.lstdip.account import Account, Sig, net_pnl
from tbf.lstdip.chain import Chain, Route, RpcError
from tbf.lstdip.fair import fair_price, read_rates
from tbf.lstdip.store import RULES, Store

SPOT = {"ETH": 0.05, "BTC": 0.002}  # 値段を見るための少額
SAMPLE_SEC = 600  # 基準用に値段を残す間隔
LOG_GAP = 0.01  # これ以上安い間は、毎回の割引を gaps に残す
USD_SEC = 300
USD_MAX_AGE = 900  # ドル価格がこれより古ければ、口座の評価額を出さず、口座は新しく買わない
RATES_RETRY_SEC = 60
SIZES_RETRY_SEC = 3600
MAX_SPREAD = 0.01  # 少額の往復の損がこれを超えるときの値段は、基準に使わない
WETH, USDC, WBTC = (
    "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",
    "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48",
    "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599",
)
USD_ROUTES = [
    Route("ethereum", "0x88e6a0c2ddd26feeb64f039a2c41296fcb3f5640", "v3", "WETH", "USDC", WETH, USDC, 18, 6, 1, "ETH"),
    Route("ethereum", "0x99ac8ca7087fa4a2a1fb6357269965a2014abc35", "v3", "WBTC", "USDC", WBTC, USDC, 8, 6, 0, "BTC"),
]

NATIVE = {  # ETH と WETH は 1:1 でいつでも替えられるので、同じものとして扱う
    "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
    WETH,
    "0x82af49447d8a07e3bd95bd0d56f35241523fbab1",
    "0x4200000000000000000000000000000000000006",
}


def pair(r: Route) -> tuple[str, str]:
    a, q = ("eth" if x.lower() in NATIVE else x.lower() for x in (r.asset_addr, r.quote_addr))
    return a, q


class Watcher:
    def __init__(
        self,
        chain: Chain,
        usd_chain: Chain,
        routes: list[Route],
        store: Store,
        sizes: list[int],
        gas_units: int,
        tip_gwei: float,
        rules: e.Rules = e.Rules(),
        say: Callable[[str], None] = print,
    ) -> None:
        self.chain, self.usd_chain, self.routes, self.store = chain, usd_chain, routes, store
        self.sizes, self.gas_units, self.tip, self.rules, self.say = sizes, gas_units, tip_gwei, rules, say
        self.account = Account(store, chain.name, max(sizes), rules)  # 1 回の金額が複数なら、大きいほう
        self.new_sigs: list[Sig] = []  # この回に出た合図
        self.usd: dict[str, float] = {}
        self.usd_at = 0.0
        self._replay_ts: Optional[int] = None
        self._replay_block: Optional[int] = None
        self._eth_block: Optional[int] = None
        self.rates: dict[str, float] = {}
        self.rates_at = self.rates_try = 0.0
        self.sizes_try = 0.0
        self.sigs: dict[tuple[str, int], tuple[int, e.Signal]] = {}
        self.last_try: dict[tuple[str, int], float] = {}
        self.refs: dict[str, tuple[int, Optional[float]]] = {}
        self.sampled = 0.0
        self.sized: Optional[int] = None  # 対象のプールを決め終えた日
        self.small: set[tuple[str, int]] = {(r.key, s) for r in routes for s in sizes}  # 厚みを確かめるまでは対象外
        self.pos: dict[tuple[str, int], tuple[int, e.Position]] = {}
        self.by_key = {r.key: r for r in routes}
        mine = f"{chain.name}:%"
        # 設定から外したプールでも、建玉があるうちは見続ける
        for x in store.rows("SELECT body FROM routes WHERE route IN (SELECT route FROM trades WHERE close_ts IS NULL) AND route LIKE ?", mine):
            old = Route(**json.loads(x["body"]))
            self.by_key.setdefault(old.key, old)
        for x in store.rows("SELECT route FROM status WHERE route LIKE ?", mine):
            if x["route"] not in {r.key for r in routes}:
                store.run("DELETE FROM status WHERE route = ?", x["route"])
        store.run("DELETE FROM excluded WHERE route LIKE ?", mine)
        for key, size in self.small:
            store.run("INSERT INTO excluded VALUES (?,?)", key, size)
        # 前回の停止で、結果を見られなかった合図
        store.run("UPDATE signals SET result = 'lost', account_result = CASE WHEN account_result = 'pending' THEN 'lost' END WHERE result IS NULL AND route LIKE ?", mine)
        for t in store.rows("SELECT * FROM trades WHERE close_ts IS NULL AND route LIKE ?", mine):
            if t["route"] in self.by_key:
                p = e.Position(t["open_ts"], t["ref"], t["paid"], t["got"], t["usd"], t["open_gas_usd"])
                self.pos[t["route"], t["size"]] = (t["id"], p)

    # ---- 基準の値段 ----
    def backfill(self, block: Optional[int] = None, per_day: int = 6, budget_sec: float = 1e9) -> tuple[int, bool]:
        """過去 7 日ぶんの値段を過去のブロックから読む (足りない日・足りないプールだけ)。(読んだ回数, 全部そろったか) を返す。
        見張りを長く止めないよう、budget_sec を過ぎるか 3 回続けて失敗したら途中でやめる"""
        head, end = block or self.chain.head(), time.monotonic() + budget_sec
        today, added, near, fails, need = int(self.chain.read([], block).ts // e.DAY), 0, head, 0, (per_day + 1) // 2
        missing: dict[int, tuple[list[Route], int]] = {}
        for d in range(today - 1, today - self.rules.ref_days - 1, -1):
            have = {x["route"]: x["n"] for x in self.store.rows("SELECT route, COUNT(*) n FROM prices WHERE ts >= ? AND ts < ? GROUP BY route", d * e.DAY, (d + 1) * e.DAY)}
            # 読んだが薄くて使えなかった日も「読んだ」に数える (毎時間読み直さないため)
            tried = {x["route"]: x["n"] for x in self.store.rows("SELECT route, n FROM filled WHERE day = ?", d)}
            todo = [r for r in self.routes if max(have.get(r.key, 0), tried.get(r.key, 0)) < need]
            if todo:
                missing[d] = todo, min(tried.get(r.key, 0) for r in todo)
        # 時間切れになっても基準を作れるよう、まず各日を 1 回ずつ読む。次回は読んだ時刻の続きから。
        slots = sorted(range(per_day), key=lambda k: (k % 2, k))
        for i in range(per_day):
            for d, (todo, offset) in missing.items():
                if i + offset >= per_day:
                    continue
                k = slots[i + offset]
                if time.monotonic() > end or fails >= 3:
                    self.refs.clear()
                    return added, False
                try:
                    near = self.chain.block_at((d + (k + 0.5) / per_day) * e.DAY, e.DAY / per_day / 4, near)
                    snap = self.chain.read(self._ref_quotes(todo), near)
                except RpcError as err:
                    fails += 1
                    self.say(f"{self.chain.name}: 過去の値段が読めない ({err})")
                    continue
                self._save_prices(todo, snap.ts, snap.out)
                for r in todo:
                    self.store.run("INSERT INTO filled VALUES (?,?,1) ON CONFLICT(route, day) DO UPDATE SET n = n + 1", r.key, d)
                added, fails = added + 1, 0
        self.refs.clear()
        return added, fails == 0

    def _spot_quotes(self) -> list[tuple[Route, str, float]]:
        return [(r, "buy", SPOT[r.unit]) for r in self.routes]

    def _ref_quotes(self, routes: list[Route]) -> list[tuple[Route, str, float]]:
        return [(r, side, SPOT[r.unit]) for side in ("buy", "sell") for r in routes]

    def _save_prices(self, routes: list[Route], ts: int, out: list[Optional[float]]) -> None:
        """買う値段と売る値段の中間を残す。片側だけだとプールの手数料ぶんずれて、戻っても売れなくなる。
        両者が離れているときは、片側の在庫が空で値段に意味が無いので捨てる (使うと、在庫が戻っただけで割安に見える)"""
        n = len(routes)
        for r, got, sold in zip(routes, out[:n], out[n:]):
            if got and sold and sold * got >= SPOT[r.unit] ** 2 * (1 - MAX_SPREAD):
                self.store.add_price(r.key, ts, (sold / got) ** 0.5)

    def ref(self, route: Route, ts: float) -> Optional[float]:
        d = int(ts // e.DAY)
        if self.refs.get(route.key, (None, None))[0] != d:
            daily: dict[int, list[float]] = {}
            lo = (d - self.rules.ref_days) * e.DAY
            for row in self.store.rows("SELECT ts, price FROM prices WHERE route = ? AND ts >= ? AND ts < ?", route.key, lo, d * e.DAY):
                daily.setdefault(row["ts"] // e.DAY, []).append(row["price"])
            self.refs[route.key] = (d, e.reference(daily, ts, self.rules))
        return self.refs[route.key][1]

    # ---- 対象にするプール ----
    def _update_sizes(self, ts: int) -> None:
        """1 日 1 回、ふだんの厚みで対象のプールを決め直す。読めなければ、前の日の対象のまま次の機会に読み直す"""
        today = ts // e.DAY
        if self.sized == today or not self.routes or ts < self.sizes_try:
            return
        days, ok = range(today - self.rules.size_days, today), True
        for d in reversed(days):  # 途中で失敗しても、一番新しい日は読めているように
            have = {(x["route"], x["size"]) for x in self.store.rows("SELECT route, size FROM sizes WHERE day = ? AND loss < 1", d)}
            if all((r.key, s) in have for r in self.routes for s in self.sizes):
                continue
            try:
                self._measure(d)
            except RpcError as err:
                self.say(f"{self.chain.name}: 過去の厚みが読めない ({err})")
                ok = False
                self.sizes_try = ts + SIZES_RETRY_SEC  # 見張りを何度も止めないよう、間をあける
                break
        small = set()
        for r in self.routes:
            for s in self.sizes:
                rows = self.store.rows("SELECT loss FROM sizes WHERE route = ? AND size = ? AND day >= ? AND day < ?", r.key, s, days.start, today)
                if not e.big_enough([x["loss"] for x in rows], self.rules):
                    small.add((r.key, s))
        if not ok and self.sized is not None:
            return
        for (key, s), word in [(k, "外す") for k in sorted(small - self.small)] + [(k, "戻す") for k in sorted(self.small - small) if self.sized is not None]:
            self.say(f"{key} ${s}: ふだんの厚みを見て対象{'から' if word == '外す' else 'に'}{word}")
        self.small = small
        self.store.run("DELETE FROM excluded WHERE route LIKE ?", f"{self.chain.name}:%")
        for key, s in small:
            self.store.run("INSERT INTO excluded VALUES (?,?)", key, s)
        if ok:
            self.sized = today

    def _measure(self, day: int) -> None:
        """その日の昼 (UTC) に、全額を一番高く売れるプールで売ったときの、中間の値段からの損。
        値段が無いときは 1 (全損)。一時的に読めなかっただけかもしれないので、1 の日は翌日以降に読み直す"""
        block, n = self.chain.block_at((day + 0.5) * e.DAY, 3600, self._replay_block), len(self.routes)
        out = self.chain.read(self._ref_quotes(self.routes), block).out
        mid = {r.key: (sold / got) ** 0.5 for r, got, sold in zip(self.routes, out[:n], out[n:]) if got and sold}
        ask = [(r, s, s / self.usd[r.unit] / mid[r.key]) for r in self.routes if r.key in mid for s in self.sizes]
        price = {(r.key, s): (o or 0.0) / amt for (r, s, amt), o in zip(ask, self.chain.read([(r, "sell", amt) for r, _, amt in ask], block).out)}
        for r in self.routes:
            for s in self.sizes:
                best = max(price.get((x.key, s), 0.0) for x in self._venues(r))
                loss = 1 - best / mid[r.key] if r.key in mid else 1.0
                self.store.run("INSERT INTO sizes VALUES (?,?,?,?) ON CONFLICT(route, size, day) DO UPDATE SET loss = min(loss, excluded.loss)", r.key, s, day, loss)

    # ---- 1 回ぶん ----
    def _now(self) -> float:
        """再生中は計算にかかった時間ではなく、読んだブロックの時刻で更新する。"""
        return self._replay_ts if self._replay_ts is not None else time.time()

    def _ethereum_before(self, ts: float) -> int:
        """その時刻以前で直近の Ethereum ブロック。block_at の近似では未来の値も返りうる。"""
        b = self.usd_chain.block_at(ts, 60)
        for _ in range(8):
            t = self.usd_chain.read([], b).ts
            if t > ts:
                b -= 1
            elif t + 12 <= ts and self.usd_chain.read([], b + 1).ts <= ts:
                b += 1
            elif ts - t <= 60:
                return b
            else:
                break
        raise RpcError(f"ethereum: {ts} 以前のブロックが見つからない")

    def _ethereum_at(self, block: Optional[int]) -> Optional[int]:
        """L2 の再生中は、ドル価格と交換比率の読み取りを同じブロックにそろえる。"""
        if block is None or self.chain.name == "ethereum":
            return block
        if self._eth_block is None:
            self._eth_block = self._ethereum_before(self._now())
        return self._eth_block

    def _quote_usd(self, at: Optional[int]) -> tuple[int, dict[str, float]]:
        snap = self.usd_chain.read([(USD_ROUTES[0], "sell", 1.0), (USD_ROUTES[1], "sell", 0.01)], at)
        eth, btc = snap.out
        if not eth or not btc:
            raise RpcError("ETH / BTC のドル価格が読めない")
        return snap.ts, {"ETH": eth, "BTC": btc / 0.01}

    def _update_usd(self, block: Optional[int]) -> None:
        now = self._now()
        if self.usd and now - self.usd_at < USD_SEC:
            return
        _, self.usd = self._quote_usd(self._ethereum_at(block))
        self.usd_at = now

    def _record_fx(self, tid: int, ts: int, unit: str, gas: float, block: Optional[int], *, buy: bool) -> None:
        """検算専用の換算レート。通常の口座の価格キャッシュや売買の判定には反映しない。"""
        try:
            at, usd = self._quote_usd(self._ethereum_at(block))
            if at > ts:  # 見積もり後に Ethereum のブロックが進んだ
                at, usd = self._quote_usd(self._ethereum_before(ts))
            if not 0 <= ts - at <= 60:
                raise RpcError("売買時点のドル価格が読めない")
        except RpcError as err:
            self.say(f"{self.chain.name}: 検算用のドル価格が読めない ({err})")
            return
        gas_usd = gas * usd["ETH"] / self.usd["ETH"]
        if buy:
            self.store.run("UPDATE trades SET fx_open_ts=?, fx_open_usd=?, fx_open_gas=? WHERE id=?", at, usd[unit], gas_usd, tid)
        else:
            self.store.run("UPDATE trades SET fx_close_ts=?, fx_close_usd=?, fx_close_gas=? WHERE id=?", at, usd[unit], gas_usd, tid)

    def _update_rates(self, block: Optional[int]) -> None:
        """発行元の交換比率。古い値で買わないよう、1 時間読めなければ捨てる (その間は買わない。売りには使わない)"""
        now = self._now()
        if self.rates and now - self.rates_at < USD_SEC:
            return
        if now - self.rates_at > 3600:
            self.rates = {}
        failing = self.rates_try > self.rates_at  # 前回の読み取りに失敗したまま
        if failing and now - self.rates_try < RATES_RETRY_SEC:
            return
        self.rates_try = now
        try:
            self.rates, self.rates_at = read_rates(self.usd_chain, self._ethereum_at(block)), now
        except RpcError as err:
            if not failing:
                self.say(f"{self.chain.name}: 交換比率が読めない ({err})")

    def _venues(self, r: Route) -> list[Route]:
        """r で買ったものを売れるプール。買ったプールが先頭"""
        return [r] + [x for x in self.routes if x.key != r.key and pair(x) == pair(r)]

    def _gas(self, block: Optional[int]) -> float:
        return self.gas_units * (self.chain.base_fee(block) + self.tip) * 1e-9 * self.usd["ETH"]

    def usd_fresh(self) -> bool:
        return bool(self.usd) and self._now() - self.usd_at <= USD_MAX_AGE

    def tick(self, block: Optional[int] = None) -> int:
        self.new_sigs = []
        ts = self._tick(block)
        fresh = self.usd_fresh()
        if fresh and self.new_sigs:
            self._order(block)
        self.account.observe(ts, self.usd if fresh else None)
        return ts

    def _order(self, block: Optional[int]) -> None:
        """口座が、この回の合図から 1 つ選ぶ。買うときと同じ条件を今の値段で確かめ、買えないと分かっているものには出さない"""
        try:
            for x in self.account.candidates(self.new_sigs):
                if self._check(x.route, x.paid, x.got, x.ref, block)[0] == "open":
                    self.account.order = x.id
                    self.store.run("UPDATE signals SET account_result = 'pending' WHERE id = ?", x.id)
                    self.say(f"{self.chain.name}: 口座は {x.route.asset}/{x.route.quote} {x.route.pool[:10]} ({x.disc:.2%} 安) に注文を出したことにする")
                    return
        except RpcError as err:  # 口座が 1 回見送るだけ。見張りは止めない
            self.say(f"{self.chain.name}: 口座の注文の確認ができず見送る ({err})")

    def _check(self, r: Route, paid: float, got: float, ref: float, block: Optional[int]) -> tuple[str, Optional[float], Optional[float], float]:
        """(買ってよければ open、だめなら理由, 売り戻した量, 発行元の価値, ガス代)"""
        venues, fair, gas = self._venues(r), fair_price(r, self.rates), self._gas(block)
        # 買う前の状態で全量を売り戻した量。自分の買いで同じプールの値段は上がるので、厳しめの見方
        back = max((o for o in self.chain.read([(x, "sell", got) for x in venues], block).out if o), default=None)
        result = e.blocked(ref, fair, paid, got, back, self.rules) or "open"
        if result == "open" and e.expected_usd(ref, paid, got, self.usd[r.unit], gas, self.rules) <= 0:
            result = "gas"
        return result, back, fair, gas

    def _refresh(self, block: Optional[int]) -> None:
        try:
            self._update_usd(block)
        except RpcError:
            if not self.usd:  # 一度でも読めていれば前の値で続ける (見張りは続け、口座の評価額は USD_MAX_AGE で止める)
                raise
        self._update_rates(block)

    def _tick(self, block: Optional[int]) -> int:
        self._replay_block, self._eth_block = block, None
        # 通常はプールを見る前に換算レートを読む。再生時は対象ブロックの時刻を先に確かめる。
        if block is None:
            self._replay_ts = None
            self._refresh(None)
        held = [(k, self._venues(self.by_key[k[0]]), p) for k, (_, p) in self.pos.items()]
        snap = self.chain.read(self._spot_quotes() + [(x, "sell", p.got) for _, v, p in held for x in v], block)
        ts, n = snap.ts, len(self.routes)
        if block is not None:
            self._replay_ts = ts
            self._refresh(block)
        if ts - self.sampled >= SAMPLE_SEC:
            ref = self.chain.read(self._ref_quotes(self.routes), block)
            self._save_prices(self.routes, ref.ts, ref.out)
            for r, got in zip(self.routes, snap.out[:n]):
                self.store.run("INSERT OR REPLACE INTO status VALUES (?,?,?,?)", r.key, ts, self.ref(r, ts) is not None, got is not None)
            self._update_sizes(ts)
            self.sampled = ts
        at = n
        for k, venues, p in held:
            self._on_position(k, venues, p, ts, snap.out[at : at + len(venues)], block)
            at += len(venues)

        ask = []  # (route, 大きさ, 払う量, 基準, 少額の割引)
        for r, got in zip(self.routes, snap.out[:n]):
            for size in self.sizes:
                k = (r.key, size)
                if k in self.pos:
                    continue
                sig = self.sigs.get(k, (0, None))[1]
                ref = sig.ref if sig else self.ref(r, ts)
                if ref is None or (got is None and sig is None):
                    continue
                spot = e.discount(SPOT[r.unit], got, ref) if got else -1.0
                if sig or spot >= LOG_GAP:
                    ask.append((r, size, sig.paid if sig else size / self.usd[r.unit], ref, spot))
        if ask:
            full = self.chain.read([(r, "buy", paid) for r, _, paid, _, _ in ask], block)
            for (r, size, paid, ref, spot), got in zip(ask, full.out):
                self._on_flat(r, size, paid, ref, spot, got, full.ts, block)
        if all(self.ref(r, ts) is None for r in self.routes):
            raise RpcError(f"{self.chain.name}: 基準の値段が 1 つも無く、見張れていない")
        return ts

    def _on_flat(self, r: Route, size: int, paid: float, ref: float, spot: float, got: Optional[float], ts: int, block: Optional[int]) -> None:
        k = (r.key, size)
        full = e.discount(paid, got, ref)
        if spot >= LOG_GAP:
            self.store.run("INSERT OR REPLACE INTO gaps VALUES (?,?,?,?,?)", r.key, size, ts, spot, full)
        sid, sig = self.sigs.get(k, (0, None))
        d = e.on_flat(ts, spot, full, sig, self.last_try.get(k, 0), self.rules)
        if d.action == "signal":
            cur = self.store.run("INSERT INTO signals(route,size,ts,ref,spot_disc,first_disc) VALUES (?,?,?,?,?,?)", r.key, size, ts, ref, spot, full)
            self.sigs[k] = (int(cur.lastrowid or 0), e.Signal(ts, ref, paid, full))
            self.last_try[k] = ts
            if k not in self.small and got and full is not None:
                self.new_sigs.append(Sig(int(cur.lastrowid or 0), r, size, paid, got, ref, full))
        elif d.action in ("open", "missed"):
            result, cost = d.action, None
            if d.action == "open" and k in self.small:
                result = "small"
            elif d.action == "open" and got:
                result, back, fair, gas = self._check(r, paid, got, ref, block)
                if result == "open":
                    cost = self.account.cost(sid, r, size) if self.usd_fresh() else None
                    self._open(r, size, paid, got, ref, full or 0.0, ts, back, fair, gas, cost)
            account_result = None
            if sid == self.account.order:
                account_result = "stale_usd" if result == "open" and cost is None else result
            del self.sigs[k]
            self.account.done(sid)
            self.store.run("UPDATE signals SET fill_ts=?, fill_disc=?, result=?, account_result=? WHERE id=?", ts, full, result, account_result, sid)
            if account_result == "open":
                tid, pos = self.pos[k]
                self._record_fx(tid, ts, r.unit, pos.gas_usd, block, buy=True)

    def _open(self, r: Route, size: int, paid: float, got: float, ref: float, disc: float, ts: int, back: Optional[float], fair: Optional[float], gas: float, cost: Optional[float]) -> None:
        p = e.Position(ts, ref, paid, got, self.usd[r.unit], gas)
        cur = self.store.run(
            "INSERT INTO trades(route,size,open_ts,ref,paid,got,usd,disc,exit_now,open_gas_usd,rules,fair,account_cost) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            r.key, size, ts, ref, paid, got, p.usd, disc, back / (got * ref) if back else None, p.gas_usd, RULES, fair, cost,
        )
        self.store.run("INSERT OR REPLACE INTO routes VALUES (?,?)", r.key, json.dumps(asdict(r)))
        self.pos[r.key, size] = (int(cur.lastrowid or 0), p)
        who = "口座" if cost is not None else "見張りのみ"
        self.say(f"[paper] 買い ({who}) {r.chain} {r.asset}/{r.quote} {r.pool[:10]} ${size} 割引 {disc:.2%}")

    def _on_position(self, k: tuple[str, int], venues: list[Route], p: e.Position, ts: int, outs: list[Optional[float]], block: Optional[int]) -> None:
        """同じ組のプールのうち、全量を一番高く売れる所で売る"""
        tid, r, usd = self.pos[k][0], venues[0], self.usd[venues[0].unit]
        out, where = max(((o or 0.0, x) for o, x in zip(outs, venues)), key=lambda v: v[0])
        d = e.on_position(ts, out or None, p, self.rules)
        if d.action not in ("close", "timeout"):
            self.store.run("UPDATE trades SET last_mark=?, usd_now=?, reason=? WHERE id=?", out or None, usd, "stuck" if d.action == "stuck" else None, tid)
            return
        gas = self._gas(block)
        pnl, spot = e.pnl_usd(p, out, gas), e.spot_pnl_usd(p, out, usd, gas)
        cost = self.store.rows("SELECT account_cost FROM trades WHERE id=?", tid)[0]["account_cost"]
        # 口座の分は、ドル価格が読めてから損益を決める (Account.observe)
        usd_now = usd if cost is None or self.usd_fresh() else None
        self.store.run(
            "UPDATE trades SET close_ts=?, sold=?, sold_pool=?, own_out=?, close_gas_usd=?, pnl_usd=?, spot_pnl_usd=?, usd_now=?, reason=?, last_mark=? WHERE id=?",
            ts, out, where.pool, outs[0], gas, pnl, spot, usd_now, d.action, out, tid,
        )
        del self.pos[k]
        self.last_try[k] = ts
        at = "" if where.key == r.key else f" 売り先 {where.pool[:10]}"
        if cost is None:
            result = f"見張りのみ、損益 {pnl:+.1f} ドル、値動き込み {spot:+.1f} ドル"
        elif usd_now is None:
            result = "口座、ドル換算待ち"
        else:
            net = net_pnl(spot, cost, p.gas_usd, gas)
            result = f"口座、値動き・両替込み {net:+.1f} ドル"
        self.say(f"[paper] 売り {r.chain} {r.asset}/{r.quote} {r.pool[:10]} ${k[1]}{at} {result} ({d.action}, {(ts - p.ts) / 3600:.1f} 時間)")
        if cost is not None:
            self._record_fx(tid, ts, r.unit, gas, block, buy=False)
