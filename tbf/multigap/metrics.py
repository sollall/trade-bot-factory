"""紙上売買の集計をイベントループから取得。DB の全件走査は起動時のみ。"""
import json
from collections import Counter

from tbf.promtext import Lines


class Metrics:
    def __init__(self, runtime):
        self.runtime = runtime
        self.cursor = 0
        self.events = Counter()
        self.net = 0.0
        self.update()

    def update(self):
        rows = self.runtime.bot.ledger.db.execute(
            "SELECT rowid,kind,data FROM hybrid_log WHERE rowid > ? ORDER BY rowid", (self.cursor,))
        for rowid, kind, data in rows:
            self.events[kind] += 1
            if kind in ("close", "flatten"):
                self.net += json.loads(data)["net"]
            self.cursor = rowid

    def render(self, now):
        self.update()
        rt = self.runtime
        out = Lines()
        books = []
        for venue, group in rt.groups.items():
            valid = sum(rt.bot.fresh(m, now) is not None for m in group.values())
            for state, count in (("target", len(group)), ("fresh", valid)):
                books.append(({"venue": venue, "state": state}, count))
        out.metric("multigap_books", "Markets by venue and book state.", "gauge", books)
        out.metric("multigap_last_step_seconds", "Last paper loop iteration.", "gauge",
                   [({}, rt.last_step / 1000)])
        out.metric("multigap_events_total", "Paper events since DB creation.", "counter",
                   [({"kind": k}, self.events[k]) for k in ("entry", "hedge", "late", "close", "flatten")])
        out.metric("multigap_net_usd", "Realized paper PnL after fees.", "gauge", [({}, self.net)])
        positions = list(rt.bot.positions.values())
        out.metric("multigap_positions", "Open paper positions.", "gauge",
                   [({"state": "hedged"}, sum(p.hedge is not None for p in positions)),
                    ({"state": "unhedged"}, sum(p.hedge is None for p in positions))])
        return out.text()
