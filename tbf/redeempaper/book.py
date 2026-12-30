"""SQLite の仮想台帳。通信中はトランザクションを保持しない。"""
import json
import sqlite3
from dataclasses import asdict
from datetime import datetime, timezone

from tbf.promtext import Lines

from .engine import DAY, RULES, UNIT, State, Tick, step


ENTRY_ACTIONS = {"SIGNAL", "PENDING", "OPEN", "CANCEL", "SKIP", "ATOMIC"}
ACTIONS = ENTRY_ACTIONS | {"WAIT", "REVIEW", "CLOSE"}
# Only static notes are safe as labels. RPC messages and timestamps stay in SQLite.
METRIC_NOTES = {
    "見積もり不備", "割引不足", "費用後の余裕不足", "BTC原資未確認・不足", "即時償還枠不足",
    "ether.fi 停止", "代理出金券の有効性・確定率が未確認", "mETH 償還停止", "mETH 申請下限・オラクル遅延",
    "Lido 停止・非常モード", "Lido 申請単位外", "Threshold 申請下限・ウォレット不明", "Threshold ウォレット停止",
    "Balancer 停止・復旧モード", "Aave 停止", "長期未決済・資金拘束中", "償還待ち", "同じ割引の再計上を防止",
    "再見積もり待ち", "4ブロック後に再確認", "同一ブロックの即時償還試算", "仮想購入・償還申請",
}


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


def unit(name):
    return "BTC" if name == "tBTC" else "ETH"


def describe(t, action, note, pnl):
    line = f"{utc(t.ts)} {t.name:5} #{t.block} {action:<7} {note}"
    if pnl is not None:
        return f"{line}  paper {pnl/UNIT:+.8f} {unit(t.name)} ({pnl/t.rule.size:+.3%})"
    if not t.reason and t.payout > 0 and t.gas > 0:
        return f"{line}  償還見込 {t.payout/UNIT:.8f} {unit(t.name)}　費用後見込 {t.net()/t.rule.size:+.3%}"
    return line


class Book:
    def __init__(self, path=":memory:"):
        # One writer in the scan thread. The runner reads only after joining it.
        self.db = sqlite3.connect(path, timeout=10, check_same_thread=False)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS states(name TEXT PRIMARY KEY, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS ticks(
                name TEXT, block INTEGER, ts INTEGER, action TEXT, note TEXT, pnl TEXT,
                body TEXT NOT NULL, PRIMARY KEY(name, block)
            );
            CREATE INDEX IF NOT EXISTS by_time ON ticks(ts);
            CREATE TABLE IF NOT EXISTS faults(ts INTEGER, net TEXT, message TEXT);
        """)

    def states(self):
        result = {k: State() for k in RULES}
        for name, body in self.db.execute("SELECT name,body FROM states"):
            result[name] = State(**json.loads(body))
        return result

    def record(self, t):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            state = self.states()[t.name]
            action, reason, pnl = step(state, t)
            if action != "IGNORE":
                self.db.execute("INSERT INTO ticks VALUES (?,?,?,?,?,?,?)",
                                (t.name, t.block, t.ts, action, reason, None if pnl is None else str(pnl),
                                 json.dumps(asdict(t), ensure_ascii=False)))
                self.db.execute("INSERT OR REPLACE INTO states VALUES (?,?)",
                                (t.name, json.dumps(asdict(state))))
                # Keep signals, trades and cancellations indefinitely.
                self.db.execute("""DELETE FROM ticks WHERE ts < ?
                                   AND action IN ('SKIP','PENDING','WAIT','REVIEW')
                                   AND block < (SELECT MAX(block) FROM ticks x WHERE x.name=ticks.name)""",
                                (t.ts - 7 * DAY,))
        return describe(t, action, reason, pnl)

    def fault(self, net, ts, message, names):
        # Discard pending quotes only. An RPC outage cannot settle or release a position.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for name, state in self.states().items():
                if name in names and state.signal:
                    state.signal = 0
                    self.db.execute("UPDATE states SET body=? WHERE name=?", (json.dumps(asdict(state)), name))
                    message += f" / {name} 合図取消"
            self.db.execute("INSERT INTO faults VALUES (?,?,?)", (ts, net, message))
            self.db.execute("DELETE FROM faults WHERE ts < ?", (ts - 7 * DAY,))

    def report(self, latest=True):
        lines = ["PAPER | 通貨別・経路別の決済試算。未決済分は含めません。"]
        for name, state in self.states().items():
            rows = self.db.execute("SELECT action,pnl FROM ticks WHERE name=? AND (pnl IS NOT NULL OR action='SIGNAL')",
                                   (name,)).fetchall()
            pnl = [int(x) for _, x in rows if x is not None]
            signals = sum(a == "SIGNAL" for a, _ in rows)
            lines.append(f"{name:5}  合図 {signals}  決済 {len(pnl)}  損益 {sum(pnl)/UNIT:+.8f} {unit(name)}")
            if state.position:
                buy = Tick(**state.position)
                lines.append(f"  拘束中 {buy.rule.size/UNIT:g} {unit(name)}　仮想購入 {utc(buy.ts)}")
            if not latest:
                continue
            row = self.db.execute("SELECT body,action,note,pnl FROM ticks WHERE name=? ORDER BY block DESC LIMIT 1",
                                  (name,)).fetchone()
            if row:
                body, a, note, value = row
                lines.append("  " + describe(Tick(**json.loads(body)), a, note, None if value is None else int(value)))
            else:
                lines.append("  未観測")
        failures = self.db.execute("SELECT ts,net,message FROM faults ORDER BY ts DESC LIMIT 1").fetchone()
        if failures:
            ts, net, message = failures
            lines.append(f"直近の通信失敗 {utc(ts)} {net} {message}")
        return "\n".join(lines)

    def metrics(self):
        out = Lines()
        metrics = {k: [] for k in ("last_sample_seconds", "open", "signals", "closed", "pnl_native",
                                   "last_action", "net_ratio")}
        for name, state in self.states().items():
            labels = {"route": name, "unit": unit(name)}
            rows = self.db.execute(
                "SELECT action,pnl FROM ticks WHERE name=? AND (pnl IS NOT NULL OR action='SIGNAL')",
                (name,)).fetchall()
            pnl = [int(v) for _, v in rows if v is not None]
            metrics["last_sample_seconds"].append((labels, state.ts))
            metrics["open"].append((labels, int(bool(state.position))))
            metrics["signals"].append((labels, len(rows) - len(pnl)))
            metrics["closed"].append((labels, len(pnl)))
            metrics["pnl_native"].append((labels, sum(pnl) / UNIT))
            last = self.db.execute("SELECT action,body,note FROM ticks WHERE name=? ORDER BY block DESC LIMIT 1",
                                   (name,)).fetchone()
            if last:
                action = last[0] if last[0] in ACTIONS else "UNKNOWN"
                tick = Tick(**json.loads(last[1]))
                reason = last[2] if last[2] in METRIC_NOTES else "その他"
                if tick.reason.startswith("読取失敗"):
                    action, reason = "READ_ERROR", "読取失敗"
                elif action == "CLOSE":
                    reason = "償還推定"
                metrics["last_action"].append(({**labels, "action": action, "reason": reason}, 1))
                # Price estimate only. Capacity and signal checks are separate.
                if action in ENTRY_ACTIONS and not tick.reason and min(tick.tokens, tick.payout, tick.gas) > 0:
                    metrics["net_ratio"].append((labels, tick.net() / tick.rule.size))
        for key, rows in metrics.items():
            out.metric("redeempaper_" + key, key, "gauge", rows)
        out.metric("redeempaper_last_failure_seconds", "Most recent RPC error", "gauge", [
            ({"network": net}, ts) for net, ts in
            self.db.execute("SELECT net,MAX(ts) FROM faults GROUP BY net")])
        return out.text()

    def close(self):
        self.db.close()
