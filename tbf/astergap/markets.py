"""Public market metadata. pdxgap's 'pdx' fields refer to Aster in this package."""

import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.request import urlopen

from tbf.pdxgap.config import Config, from_dict
from tbf.pdxgap.market import MarketInfo


def load_config(path: Path, venue: str = "aster") -> Config:
    raw = tomllib.loads(path.read_text())
    fees = raw.pop("fees")
    if venue not in ("aster", "hyperliquid"):
        raise ValueError("unknown maker venue")
    key = f"{venue}_maker"
    if set(fees) != {key, "bn_taker"}:
        raise ValueError(f"fees requires {key} and bn_taker")
    raw["fees"] = dict(pdx_maker=fees[key], bn_taker=fees["bn_taker"])
    raw.setdefault("exclude", [])
    cfg = from_dict(raw)
    if cfg.mode != "paper" or cfg.after_max_hold != "keep":
        raise ValueError("supports paper/keep only")
    if not 1 <= len(cfg.markets) <= 66 or len(set(cfg.markets)) != len(cfg.markets):
        raise ValueError("select 1-66 distinct markets")
    if not all(re.fullmatch("[A-Z0-9]+USDT", s) for s in cfg.markets):
        raise ValueError("expected USDT symbols")
    return cfg


@dataclass(frozen=True)
class Rules:
    info: MarketInfo
    min_qty: float
    max_qty: float
    lower: float
    upper: float
    bn_min_qty: float
    bn_max_qty: float
    bn_min_usd: float


def contracts(rows: list[dict]) -> dict:
    return {
        r["symbol"]: r
        for r in rows
        if r["status"] == "TRADING"
        and r["contractType"] == "PERPETUAL"
        and r["quoteAsset"] == "USDT"
        and r["baseAsset"] + "USDT" == r["symbol"]
        and "STOCK" not in (r.get("underlyingSubType") or [])
    }


def rules_for(symbols, aster_rows, bn_rows) -> dict[str, Rules]:
    aster, bn = contracts(aster_rows), contracts(bn_rows)
    rules = {}
    for s in symbols:
        if s not in aster or s not in bn:
            continue
        a = {f["filterType"]: f for f in aster[s]["filters"]}
        b = {f["filterType"]: f for f in bn[s]["filters"]}
        lot, hedge = a["LOT_SIZE"], b["MARKET_LOT_SIZE"]
        band = a["PERCENT_PRICE"]
        info = MarketInfo(
            s,
            s,
            1.0,
            float(a["PRICE_FILTER"]["tickSize"]),
            float(lot["stepSize"]),
            float(a["MIN_NOTIONAL"]["notional"]),
            float(hedge["stepSize"]),
        )
        if min(info.tick, info.size_step, info.bn_step) <= 0:
            raise ValueError(f"invalid increments: {s}")
        rules[s] = Rules(
            info,
            float(lot["minQty"]),
            float(lot["maxQty"]),
            float(band["multiplierDown"]),
            float(band["multiplierUp"]),
            float(hedge["minQty"]),
            float(hedge["maxQty"]),
            float(b["MIN_NOTIONAL"]["notional"]),
        )
    if not rules:
        raise ValueError("no common active USDT perpetuals")
    return rules


def rows(url):
    with urlopen(url, timeout=15) as resp:
        return json.load(resp)["symbols"]


def discover(symbols):

    return rules_for(
        symbols,
        rows("https://fapi.asterdex.com/fapi/v3/exchangeInfo"),
        rows("https://fapi.binance.com/fapi/v1/exchangeInfo"),
    )
