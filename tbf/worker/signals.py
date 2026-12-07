"""外から届く通知 (アラート) の読み取り。POST /api/signals/<bot id> の本文を「通貨名 + 中身」に直す

送り元ごとに書き方が違うので、広めに受ける:
  - JSON:      {"symbol": "DOGEUSDT.P", "price": 0.123, ...}  (symbol の代わりに ticker / instId / coin / pair でもよい)
  - ただの文字: "DOGE" (1 語だけ) か、"Pump alert OKX:DOGEUSDT.P +5%" のように銘柄の形をした語を含む文。
               文の中の裸の通貨名は読まない ("Pump alert DOGE" の Pump を PUMP と読まないため)
  - URL だけ:   POST /api/signals/<bot id>?symbol=DOGE
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping, Optional, Sequence

SYMBOL_KEYS = ("symbol", "ticker", "instId", "inst_id", "coin", "pair", "base")
# 長いものから試す (USDT を USD + T と読まないように)
QUOTES = ("USDT", "USDC", "USD")
_SUFFIX = re.compile(r"(\.P|-SWAP|_PERP|-PERP|PERP)$")
_COIN = re.compile(r"^[A-Z0-9]{1,20}$")


def base_symbol(raw: str) -> Optional[str]:
    """取引所ごとの銘柄の書き方を、大文字の通貨名にそろえる。読めなければ None

    DOGE / DOGEUSDT / DOGE-USDT / DOGE-USDT-SWAP / DOGEUSDT.P / OKX:DOGEUSDT.P / DOGE/USDT:USDT -> DOGE
    """
    s = str(raw).strip().upper()
    if ":" in s:
        left, right = s.split(":", 1)
        # "DOGE/USDT:USDT" (ccxt) は左が銘柄、"OKX:DOGEUSDT.P" (TradingView) は右が銘柄
        s = left if "/" in left else right
    s = _SUFFIX.sub("", s)
    parts = [p for p in re.split(r"[-_/]", s) if p]
    if not parts:
        return None
    if len(parts) > 1:
        s = parts[0]
    else:
        s = parts[0]
        for q in QUOTES:
            if s.endswith(q) and len(s) > len(q):
                s = s[: -len(q)]
                break
    return s if _COIN.match(s) else None


def _looks_like_pair(word: str) -> bool:
    """DOGEUSDT / DOGE-USDT-SWAP / OKX:DOGEUSDT.P のように、通貨名のほかに相手通貨や取引所が付いた語か"""
    w = word.strip(".,;!?()[]\"'").upper()
    b = base_symbol(w)
    return b is not None and b != w


def symbol_in_text(text: str) -> Optional[str]:
    words = text.split()
    if len(words) == 1:
        return base_symbol(words[0])
    hit = next((w for w in words if _looks_like_pair(w)), None)
    return base_symbol(hit.strip(".,;!?()[]\"'")) if hit else None


def parse_signal(body: str, query: Mapping[str, Sequence[str]]) -> tuple[Optional[str], dict[str, Any]]:
    """(通貨名, 残しておく中身)。通貨名が読めなければ (None, 中身)"""
    text = (body or "").strip()
    data: dict[str, Any] = {}
    raw: Any = None
    if text:
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            data = parsed
            raw = next((parsed[k] for k in SYMBOL_KEYS if isinstance(parsed.get(k), str) and parsed[k].strip()), None)
        else:
            data = {"text": text[:2000]}
            found = symbol_in_text(text)
            if found:
                return found, data
    if raw is None:
        raw = next((query[k][0] for k in SYMBOL_KEYS if query.get(k)), None)
    return (base_symbol(raw) if raw is not None else None), data
