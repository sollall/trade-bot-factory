"""
状態の保存 (再起動しても続く)。

  <state>.json              いま持っている取得 (持ち高・約定・資金調達)、通算の損益。一時ファイルに書いて入れ替える (fsync)
  <state の場所>/episodes.jsonl   閉じ終わった取得 1 件 1 行 (report が読む)
  <state の場所>/fills.jsonl      約定 1 件 1 行 (Paradex と Binance。記録だけで、集計には使わない)
  <state の場所>/gaps.jsonl       Paradex の約定のチャンネルが切れていた区間 1 件 1 行

閉じた取得は、状態 (outbox) に書いてから episodes.jsonl に足す。足す前に落ちたら、次の起動で足し直す (ID で二重に足さない。
report も ID で重複を除く)。fills.jsonl は約定のたびにすぐ足すので、状態を書く前に落ちた約定は fills.jsonl にだけ残ることがある。

同じ状態のファイルを 2 つのプロセスが使わないよう、<state>.lock を握る (旧版と新版が重なったときに二重に数えない)。
"""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path


class StateStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.dir = self.path.parent
        self._lock_fd: int | None = None

    @property
    def episodes_path(self) -> Path:
        return self.dir / "episodes.jsonl"

    @property
    def gaps_path(self) -> Path:
        return self.dir / "gaps.jsonl"

    @property
    def fills_path(self) -> Path:
        return self.dir / "fills.jsonl"

    def lock(self) -> None:
        """もう 1 つ動いていたら止める"""
        self.dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise SystemExit(f"{self.path} はもう別の pdxgap が使っている (同時に 2 つは動かさない)")
        self._lock_fd = fd

    def load(self) -> dict:
        if not self.path.exists():
            return {}
        return json.loads(self.path.read_text())

    def save(self, data: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, ensure_ascii=False, indent=1))
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(self.path)

    def _append(self, p: Path, row: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def append_episode(self, row: dict) -> None:
        self._append(self.episodes_path, row)

    def append_fill(self, row: dict) -> None:
        self._append(self.fills_path, row)

    def append_gap(self, row: dict) -> None:
        self._append(self.gaps_path, row)

    def episode_ids(self) -> set[str]:
        return {r["id"] for r in read_jsonl(self.episodes_path) if "id" in r}


def read_jsonl(p: str | Path) -> list[dict]:
    p = Path(p)
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # 書きかけで落ちた最後の行
    return out
