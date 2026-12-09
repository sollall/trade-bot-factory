"""
設定 (wickladder.toml) の読み込み。

  [params]            全体の既定値
  variants = [...]    全体の既定の「置き方」の一覧 (省略可)。組ごとの variants が無い組に使う
  [[pairs]]           指値を置く組。params で上書き、variants で置き方を何通りも並べられる
                      enabled = false で止める

置き方 (variant) は params の上書きに名前を付けたもの。同じ組のスワップを 1 回読んで、置き方ごとに別々に仮想売買する。
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from tbf.wickladder.sim import Params, with_overrides


@dataclass(frozen=True)
class PairConfig:
    name: str
    chain: str
    # 指値を置く薄いプールと、値段の基準にする厚いプール (どちらも Uniswap V3 型)
    thin: str
    ref: str
    # それぞれのプールのクオート側のトークン。基準のプールだけ別のステーブルでもよい (1:1 とみなす)
    quote: str
    ref_quote: str
    params: Params
    # (置き方の名前, パラメータ)。名前が空なら組の名前だけで記録する
    variants: tuple[tuple[str, Params], ...] = field(default=())

    @property
    def pools_key(self) -> tuple[str, str, str, str, str]:
        """同じプールを読んでいるか (設定を読み直したとき、続きから読めるかの判定)"""
        return (self.chain, self.thin, self.ref, self.quote, self.ref_quote)

    def sims(self) -> list[tuple[str, Params]]:
        """記録に使う名前とパラメータの一覧"""
        if not self.variants:
            return [(self.name, self.params)]
        return [(f"{self.name}/{v}", prm) for v, prm in self.variants]


@dataclass(frozen=True)
class LadderConfig:
    pairs: list[PairConfig]
    # チェーン名 -> RPC の URL
    rpc: dict[str, str]
    poll_interval_sec: float = 12.0
    # eth_getLogs で 1 回に読むブロック数の上限
    max_block_range: int = 500


def _variants(raw: list, base: Params, overrides: dict, where: str) -> tuple[tuple[str, Params], ...]:
    out = []
    for v in raw:
        v = dict(v)
        name = str(v.pop("name", "")).strip()
        if not name or "/" in name:
            raise ValueError(f"{where}: variants の name が無いか、'/' を含んでいる")
        prm = with_overrides(with_overrides(base, v), overrides)
        prm.validate()
        out.append((name, prm))
    if len({n for n, _ in out}) != len(out):
        raise ValueError(f"{where}: variants の name が重なっている")
    return tuple(out)


def load_config(path: str | Path, overrides: dict | None = None) -> LadderConfig:
    raw = tomllib.loads(Path(path).read_text())
    if "variants" in raw.get("params", {}):
        raise ValueError("variants が [params] の中にある。全体の variants はファイルの先頭 ([params] より前) に書く")
    overrides = overrides or {}
    base = with_overrides(Params(), raw.get("params", {}))
    rpc = {name: os.environ.get(f"ARB_RPC_{name.upper()}", url) for name, url in raw.get("rpc", {}).items()}
    default_variants = raw.get("variants", [])
    pairs = []
    for p in raw.get("pairs", []):
        if not p.get("enabled", True):
            continue
        if p["chain"] not in rpc:
            raise ValueError(f"{p['name']}: [rpc] に {p['chain']} が無い")
        if "/" in p["name"]:
            raise ValueError(f"{p['name']}: 組の名前に '/' は使えない")
        # 優先順: コマンドラインの --set > 置き方 > 組ごとの params > 全体の [params]
        pair_base = with_overrides(base, p.get("params", {}))
        params = with_overrides(pair_base, overrides)
        params.validate()
        variants = _variants(p.get("variants", default_variants), pair_base, overrides, p["name"])
        quote = p["quote"].lower()
        pairs.append(
            PairConfig(p["name"], p["chain"], p["thin"].lower(), p["ref"].lower(), quote, p.get("ref_quote", quote).lower(), params, variants)
        )
    if not pairs:
        raise ValueError("no pairs configured")
    if len({p.name for p in pairs}) != len(pairs):
        raise ValueError("pair names must be unique")
    return LadderConfig(
        pairs=pairs,
        rpc=rpc,
        poll_interval_sec=float(raw.get("poll_interval_sec", 12.0)),
        max_block_range=int(raw.get("max_block_range", 500)),
    )
