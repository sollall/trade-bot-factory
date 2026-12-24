"""チェーン 1 本の見張り。1 回の tick = 全プールを読む → 合図 / 買い / 売りを判断 → 記録"""

from __future__ import annotations

import json
import time
from dataclasses import asdict
from typing import Callable, Optional

from tbf.lstdip import engine as e
from tbf.lstdip.chain import Chain, Route, RpcError
from tbf.lstdip.store import Store

SPOT = {"ETH": 0.05, "BTC": 0.002}  # 値段を見るための少額
SAMPLE_SEC = 600  # 基準用に値段を残す間隔
LOG_GAP = 0.01  # これ以上安い間は、毎回の割引を gaps に残す
USD_SEC = 300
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
        self.usd: dict[str, float] = {}
        self.usd_at = 0.0
        self.sigs: dict[tuple[str, int], tuple[int, e.Signal]] = {}
        self.last_try: dict[tuple[str, int], float] = {}
        self.refs: dict[str, tuple[int, Optional[float]]] = {}
        self.sampled = 0.0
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
        # 前回の停止で、結果を見られなかった合図
        store.run("UPDATE signals SET result = 'lost' WHERE result IS NULL AND route LIKE ?", mine)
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
        for d in range(today - 1, today - self.rules.ref_days - 1, -1):
            have = {x["route"]: x["n"] for x in self.store.rows("SELECT route, COUNT(*) n FROM prices WHERE ts >= ? AND ts < ? GROUP BY route", d * e.DAY, (d + 1) * e.DAY)}
            # 読んだが薄くて使えなかった日も「読んだ」に数える (毎時間読み直さないため)
            tried = {x["route"]: x["n"] for x in self.store.rows("SELECT route, n FROM filled WHERE day = ?", d)}
            todo = [r for r in self.routes if max(have.get(r.key, 0), tried.get(r.key, 0)) < need]
            if not todo:
                continue
            for k in sorted(range(per_day), key=lambda k: (k % 2, k)):  # 途中で切れても 1 日の片側に寄らない順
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

    # ---- 1 回ぶん ----
    def _update_usd(self, block: Optional[int]) -> None:
        if self.usd and (block is not None or time.time() - self.usd_at < USD_SEC):
            return
        at = block
        if block is not None and self.chain.name != "ethereum":  # 再生のときは、同じ時刻の Ethereum のブロック
            at = self.usd_chain.block_at(self.chain.read([], block).ts, 60)
        out = self.usd_chain.read([(USD_ROUTES[0], "sell", 1.0), (USD_ROUTES[1], "sell", 0.01)], at).out
        if not out[0] or not out[1]:
            raise RpcError("ETH / BTC のドル価格が読めない")
        self.usd, self.usd_at = {"ETH": out[0], "BTC": out[1] / 0.01}, time.time()

    def _gas(self, block: Optional[int]) -> float:
        return self.gas_units * (self.chain.base_fee(block) + self.tip) * 1e-9 * self.usd["ETH"]

    def tick(self, block: Optional[int] = None) -> int:
        try:
            self._update_usd(block)
        except RpcError:
            if not self.usd:  # 一度でも読めていれば前の値で続ける (ドル換算にしか使わない)
                raise
        held = [(k, self.by_key[k[0]], p) for k, (_, p) in self.pos.items()]
        snap = self.chain.read(self._spot_quotes() + [(r, "sell", p.got) for _, r, p in held], block)
        ts, n = snap.ts, len(self.routes)
        if ts - self.sampled >= SAMPLE_SEC:
            ref = self.chain.read(self._ref_quotes(self.routes), block)
            self._save_prices(self.routes, ref.ts, ref.out)
            for r, got in zip(self.routes, snap.out[:n]):
                self.store.run("INSERT OR REPLACE INTO status VALUES (?,?,?,?)", r.key, ts, self.ref(r, ts) is not None, got is not None)
            self.sampled = ts
        for (k, r, p), out in zip(held, snap.out[n:]):
            self._on_position(k, r, p, ts, out, block)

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
        elif d.action in ("open", "missed"):
            if d.action == "open" and got:
                self._open(r, size, paid, got, ref, full or 0.0, ts, block)
            del self.sigs[k]
            self.store.run("UPDATE signals SET fill_ts=?, fill_disc=?, result=? WHERE id=?", ts, full, d.action, sid)

    def _open(self, r: Route, size: int, paid: float, got: float, ref: float, disc: float, ts: int, block: Optional[int]) -> None:
        # 参考: 同じ瞬間に全量を売るといくらか (基準に対する割合)。出口の厚みの目安で、判断には使わない
        try:
            now = self.chain.read([(r, "sell", got)], block).out[0]
        except RpcError:
            now = None
        p = e.Position(ts, ref, paid, got, self.usd[r.unit], self._gas(block))
        cur = self.store.run(
            "INSERT INTO trades(route,size,open_ts,ref,paid,got,usd,disc,exit_now,open_gas_usd) VALUES (?,?,?,?,?,?,?,?,?,?)",
            r.key, size, ts, ref, paid, got, p.usd, disc, now / (got * ref) if now else None, p.gas_usd,
        )
        self.store.run("INSERT OR REPLACE INTO routes VALUES (?,?)", r.key, json.dumps(asdict(r)))
        self.pos[r.key, size] = (int(cur.lastrowid or 0), p)
        self.say(f"[paper] 買い {r.chain} {r.asset}/{r.quote} {r.pool[:10]} ${size} 割引 {disc:.2%}")

    def _on_position(self, k: tuple[str, int], r: Route, p: e.Position, ts: int, out: Optional[float], block: Optional[int]) -> None:
        tid = self.pos[k][0]
        d = e.on_position(ts, out, p, self.rules)
        if d.action not in ("close", "timeout"):
            self.store.run("UPDATE trades SET last_mark=?, reason=? WHERE id=?", out, "stuck" if d.action == "stuck" else None, tid)
            return
        assert out is not None
        other = [x for x in self.routes if (x.asset_addr, x.quote_addr) == (r.asset_addr, r.quote_addr) and x.pool != r.pool]
        try:
            best = max((o for o in self.chain.read([(x, "sell", p.got) for x in other], block).out if o), default=None) if other else None
        except RpcError:
            best = None
        gas = self._gas(block)
        pnl = e.pnl_usd(p, out, gas)
        self.store.run(
            "UPDATE trades SET close_ts=?, sold=?, best_other=?, close_gas_usd=?, pnl_usd=?, reason=?, last_mark=? WHERE id=?",
            ts, out, best, gas, pnl, d.action, out, tid,
        )
        del self.pos[k]
        self.last_try[k] = ts
        self.say(f"[paper] 売り {r.chain} {r.asset}/{r.quote} {r.pool[:10]} ${k[1]} 損益 {pnl:+.1f} ドル ({d.action}, {(ts - p.ts) / 3600:.1f} 時間)")
