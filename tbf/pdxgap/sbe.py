"""
Paradex の WebSocket の SBE バイナリの解読 (schema 1 version 3)。

公開チャンネルは SBE が必須で、JSON には切り替えられない (2026-12-21 に確かめた。調査リポジトリの Paradex乖離の記録.md)。
解読は paradex-py の paradex_1_0.xml から書いたもの (調査リポジトリの scripts/pdx_gap_replay.py を写した)。
知らない templateId は {"tid": n} だけ返して読み飛ばす。
"""

from __future__ import annotations

import struct

#: 接続の URL に付ける (付けないと開く前に閉じられる)
SBE_QUERY = "sbeSchemaId=1&sbeSchemaVersion=3"

NULL = -9223372036854775808
SIDE = {1: "BUY", 2: "SELL"}
FILLTYPE = {1: "FILL", 2: "LIQUIDATION", 3: "UNWIND_TRANSFER", 4: "SETTLE_MARKET", 5: "RPI", 6: "BLOCK_TRADE"}

TRADE, MARKET_SUMMARY_LEGACY, BOOK, SUMMARY, FUNDING = 1, 2, 3, 4, 5


class SbeError(Exception):
    pass


_TRADE = struct.Struct("<qqqBqqqB")
_BOOK = struct.Struct("<qqBqqqqqqqqq")
_LV = struct.Struct("<qq")
_GRP = struct.Struct("<HH")
_SUM = struct.Struct("<qqqqq")
_FUND = struct.Struct("<qqqqqqqh")
_HDR = struct.Struct("<HHHH")


def _str(b: bytes, o: int) -> tuple[str, int]:
    if o >= len(b):
        raise SbeError("truncated var-data")
    n = b[o]
    if o + 1 + n > len(b):
        raise SbeError("truncated var-data")
    return b[o + 1 : o + 1 + n].decode(), o + 1 + n


def decode_frame(b: bytes) -> dict:
    """1 フレームを解読する。時刻はミリ秒、値段と数量は 1e8 で割った値"""
    if len(b) < 8:
        raise SbeError("short frame")
    bl, tid, sid, ver = _HDR.unpack_from(b, 0)
    if sid != 1:
        raise SbeError(f"schemaId {sid}")
    if bl > len(b) - 8:
        raise SbeError("truncated block")
    try:
        if tid == TRADE:
            ts, seq, _tid, side, px, sz, ca, tt = _TRADE.unpack_from(b, 8)
            m, o = _str(b, 8 + bl)
            tid_s = None
            if ver >= 2 and o < len(b):
                tid_s, o = _str(b, o)
            return {
                "tid": TRADE, "ts": ts // 1000, "seq": seq, "side": SIDE.get(side, str(side)), "px": px / 1e8, "sz": sz / 1e8,
                "created": ca // 1000, "type": FILLTYPE.get(tt, str(tt)), "m": m, "id": tid_s,
            }
        if tid == BOOK:
            f = _BOOK.unpack_from(b, 8)
            o = 8 + bl
            sides = []
            for _ in range(2):
                gb, n = _GRP.unpack_from(b, o)
                o += 4
                lv = []
                for _ in range(n):
                    a, c = _LV.unpack_from(b, o)
                    lv.append((a / 1e8, c / 1e8))
                    o += gb
                sides.append(lv)
            m, o = _str(b, o)
            # pkg 0 = 板の全体 (SNAPSHOT)、それ以外は差分
            return {"tid": BOOK, "ts": f[0] // 1000, "seq": f[1], "pkg": f[2], "bids": sides[0], "asks": sides[1], "m": m}
        if tid == SUMMARY:
            ts, seq, mark, idx, last = _SUM.unpack_from(b, 8)
            m, _ = _str(b, 8 + bl)
            return {"tid": SUMMARY, "ts": ts // 1000, "mark": mark / 1e8, "m": m}
        if tid == FUNDING:
            ts, seq, rate, index, ca, prem, r8, ph = _FUND.unpack_from(b, 8)
            m, _ = _str(b, 8 + bl)
            return {"tid": FUNDING, "ts": ts // 1000, "index": index / 1e8, "created": ca // 1000, "rate": rate / 1e8, "m": m}
        if tid == MARKET_SUMMARY_LEGACY:
            m, _ = _str(b, 8 + bl)
            return {"tid": tid, "m": m}
        return {"tid": tid}
    except struct.error as e:
        raise SbeError(str(e)) from e


# ---- テスト用: 同じ形のフレームを作る (人工データ)


def _pack_str(s: str) -> bytes:
    e = s.encode()
    return bytes([len(e)]) + e


def encode_trade(m: str, side: str, px: float, sz: float, created_ms: int, ttype: str = "FILL", seq: int = 1, trade_id: str = "t1") -> bytes:
    side_n = {v: k for k, v in SIDE.items()}[side]
    tt = {v: k for k, v in FILLTYPE.items()}[ttype]
    body = _TRADE.pack(created_ms * 1000, seq, 0, side_n, round(px * 1e8), round(sz * 1e8), created_ms * 1000, tt)
    return _HDR.pack(len(body), TRADE, 1, 3) + body + _pack_str(m) + _pack_str(trade_id)


def encode_book(m: str, seq: int, bids: list[tuple[float, float]], asks: list[tuple[float, float]], snapshot: bool, ts_ms: int = 0) -> bytes:
    body = _BOOK.pack(ts_ms * 1000, seq, 0 if snapshot else 1, *([NULL] * 9))
    out = _HDR.pack(len(body), BOOK, 1, 3) + body
    for lv in (bids, asks):
        out += _GRP.pack(16, len(lv)) + b"".join(_LV.pack(round(p * 1e8), round(s * 1e8)) for p, s in lv)
    return out + _pack_str(m)


def encode_summary(m: str, mark: float, ts_ms: int = 0) -> bytes:
    body = _SUM.pack(ts_ms * 1000, 0, round(mark * 1e8), 0, 0)
    return _HDR.pack(len(body), SUMMARY, 1, 3) + body + _pack_str(m)


def encode_funding(m: str, index: float, rate: float = 0.0, ts_ms: int = 0) -> bytes:
    body = _FUND.pack(ts_ms * 1000, 0, round(rate * 1e8), round(index * 1e8), ts_ms * 1000, 0, 0, 0)
    return _HDR.pack(len(body), FUNDING, 1, 3) + body + _pack_str(m)
