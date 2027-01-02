"""
ふだんのずれ: 取引所の値段が、Hyperliquid よりいつもどれだけ高い (安い) か。銘柄ごとに、直前の数時間の中央値で決める (docs/dexgap.md)。
指値と出口の基準を「Hyperliquid の値段 × (1 + ふだんのずれ)」にして、いつもと違うずれだけを取りに行く。

中央値なので、短い間の大きなずれには引っ張られない。窓の半分より長く続いたずれは「ふだん」になり、持ち高はその値段で閉じる
"""

from __future__ import annotations

import json
import os
from bisect import bisect_left, insort
from collections import deque
from pathlib import Path

SAMPLE_MS = 60_000     # 1 分に 1 回記録する
MIN_SAMPLES = 30       # これより少なければ、ふだんのずれは分からない
SAVE_MS = 600_000


class UsualGap:
    def __init__(self, hours: float, path: str | Path | None = None) -> None:
        self.window = int(hours * 3_600_000)
        self.path = Path(path) if path else None
        self._rows: dict[str, deque] = {}
        self._sorted: dict[str, list[float]] = {}
        self._saved = 0

    def add(self, m: str, t: int, gap: float) -> None:
        q, s = self._rows.setdefault(m, deque()), self._sorted.setdefault(m, [])
        if q and t - q[-1][0] < SAMPLE_MS:
            return
        q.append((t, gap))
        insort(s, gap)
        self._drop(m, t)

    def _drop(self, m: str, now: int) -> None:
        q, s = self._rows[m], self._sorted[m]
        while q and q[0][0] <= now - self.window:
            del s[bisect_left(s, q.popleft()[1])]

    def get(self, m: str, now: int) -> float | None:
        if m not in self._rows:
            return None
        self._drop(m, now)
        s = self._sorted[m]
        n = len(s)
        if n < MIN_SAMPLES:
            return None
        return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2

    # ---- 再起動しても、30 分待ち直さずに続ける

    def load(self, now: int) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text())
            rows = {m: [(int(t), float(g)) for t, g in xs] for m, xs in data.items()}
        except (ValueError, TypeError, AttributeError):
            return          # 壊れていれば、ためなおす
        for m, xs in rows.items():
            for t, g in xs:
                if now - self.window < t <= now:
                    self.add(m, t, g)

    def save(self, now: int) -> None:
        if self.path is None or now - self._saved < SAVE_MS:
            return
        self._saved = now
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({m: [[t, round(g, 7)] for t, g in q] for m, q in self._rows.items()}))
        os.replace(tmp, self.path)
