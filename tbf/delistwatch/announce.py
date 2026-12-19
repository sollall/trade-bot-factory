"""Binance のお知らせ (上場廃止カテゴリ) の読み取りと、正規表現での判定

お知らせ API は公式の API ではない。回数が多いと 403 / 429 が返るので、ここでは取り直しをしない
(失敗は呼び出し側が記録して、次の周回で読む)。
"""

from __future__ import annotations

import datetime as dt
import html
import json
import re
from dataclasses import dataclass, field
from typing import Optional

from tbf.http import Http

CMS = "https://www.binance.com/bapi/composite/v1/public/cms/article"
CATALOG_DELISTING = 161

# 判定の種類
SPOT_DELIST = "spot_delist"        # 現物の上場廃止 (板を記録する対象)
PAIRS_ONLY = "pairs_only"          # 取引ペアだけの廃止 (Notice of Removal …)
FUTURES_ONLY = "futures_only"      # 先物だけの廃止 (Binance Futures Will Delist …)
SAME_DAY_OTHER = "same_day_other"  # 当日に交換・停止する別種 (トークンの交換・移行など)
OTHER = "other"                    # 証拠金・Alpha・延期の告知など
KINDS = (SPOT_DELIST, PAIRS_ONLY, FUTURES_ONLY, SAME_DAY_OTHER, OTHER)
KIND_JA = {
    SPOT_DELIST: "現物の上場廃止", PAIRS_ONLY: "取引ペアだけの廃止", FUTURES_ONLY: "先物だけの廃止",
    SAME_DAY_OTHER: "当日に交換・停止する別種", OTHER: "その他",
}


class FeedError(Exception):
    """お知らせ API が読めなかった (HTTP の失敗・形が違う)"""


@dataclass(frozen=True)
class Article:
    code: str
    title: str
    release_ms: int
    article_id: int = 0


@dataclass
class RegexVerdict:
    kind: str
    symbols: list[str] = field(default_factory=list)
    # 現物の停止日時 (UTC, ms)。本文に時刻が無ければ題名の日付の 03:00 UTC を仮定する (stop_assumed = True)
    spot_stop_ms: Optional[int] = None
    stop_assumed: bool = False
    perp_settle_ms: Optional[int] = None
    # 以前の調査スクリプトの正規表現 (題名が「Binance Will Delist X on 日付」) に当たったか
    legacy_match: bool = False


def list_url(page: int, page_size: int) -> str:
    return f"{CMS}/list/query?type=1&catalogId={CATALOG_DELISTING}&pageNo={page}&pageSize={page_size}"


def detail_url(code: str) -> str:
    return f"{CMS}/detail/query?articleCode={code}"


def _load(status: int, text: str, what: str) -> dict:
    if status != 200:
        raise FeedError(f"{what}: HTTP {status}")
    try:
        d = json.loads(text)
    except ValueError:
        raise FeedError(f"{what}: JSON ではない応答") from None
    if not isinstance(d, dict) or not isinstance(d.get("data"), dict):
        raise FeedError(f"{what}: data が無い (code={d.get('code') if isinstance(d, dict) else None})")
    return d["data"]


def parse_list(status: int, text: str) -> list[Article]:
    data = _load(status, text, "list")
    cats = data.get("catalogs") or []
    if not cats:
        raise FeedError("list: catalogs が空")
    out = []
    for a in cats[0].get("articles") or []:
        try:
            out.append(Article(str(a["code"]), str(a["title"]).strip(), int(a["releaseDate"]), int(a.get("id") or 0)))
        except (KeyError, TypeError, ValueError):
            raise FeedError("list: 記事の形が違う") from None
    return out


def body_text(body: object) -> str:
    """本文 (節の木を JSON にした文字列) から、文字の部分だけを順に取り出す"""
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            return _clean(re.sub(r"<[^>]+>", " ", body))
    parts: list[str] = []

    def walk(n: object) -> None:
        if isinstance(n, dict):
            if isinstance(n.get("text"), str):
                parts.append(n["text"])
            walk(n.get("child"))
        elif isinstance(n, list):
            for c in n:
                walk(c)

    walk(body)
    return _clean(" ".join(parts))


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(s).replace("\xa0", " ")).strip()


def parse_detail(status: int, text: str) -> str:
    data = _load(status, text, "detail")
    return body_text(data.get("body") or "")


async def fetch_list(http: Http, page: int, page_size: int) -> list[Article]:
    return parse_list(*await http.request("GET", list_url(page, page_size)))


async def fetch_body(http: Http, code: str) -> str:
    return parse_detail(*await http.request("GET", detail_url(code)))


# ---- 正規表現での判定 ----

# 以前の調査スクリプト (wiki の scripts/delisting_short.py) と同じ形。LLM との比較用にそのまま残す
LEGACY_RE = re.compile(r"Binance Will Delist (.+) on (\d{4}-\d{2}-\d{2})$")
# 上を少し広げたもの。「Binance Announced the First Batch of Vote to Delist Results and Will Delist A, B on 日付」も拾う。
# 先物・証拠金・Alpha などの告知 (「Binance Margin And Loans Will Delist …」) は拾わない
SPOT_RE = re.compile(
    r"Binance (?!Futures|Margin|Alpha|Loans|Options|Earn|Convert|Pay)(?:.*\s)?Will Delist (.+) on (\d{4}-\d{2}-\d{2})$",
    re.IGNORECASE,
)
_STOP_RE = re.compile(r"cease trading on all spot trading pairs[^.]*?\bat\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) \(UTC\)", re.IGNORECASE)
_SETTLE_RE = re.compile(r"Futures will close all positions[^.]*?\bat\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) \(UTC\)", re.IGNORECASE)
# 1 文字の銘柄もある (2026-06 の「Binance Will Delist COS, D, HIGH, MBOX on …」の D)
_SYMBOL_RE = re.compile(r"[A-Z0-9]{1,15}")


def utc_ms(s: str) -> Optional[int]:
    """"2026-12-22 03:00" / "2026-12-22T03:00:00Z" / "2026-12-22" (UTC) を ms に。読めなければ None"""
    s = (s or "").strip().replace("T", " ").replace("(UTC)", "").replace("UTC", "").rstrip("Z").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return int(dt.datetime.strptime(s, fmt).replace(tzinfo=dt.timezone.utc).timestamp() * 1000)
        except ValueError:
            continue
    return None


def fmt_utc(ms: Optional[int]) -> str:
    if ms is None:
        return "-"
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%Y-%m-%d %H:%M")


def split_symbols(s: str) -> list[str]:
    out = []
    for tok in re.split(r",|&|\band\b", s):
        tok = tok.strip()
        if _SYMBOL_RE.fullmatch(tok) and tok not in out:
            out.append(tok)
    return out


def regex_verdict(title: str, body: str) -> RegexVerdict:
    t = title.strip()
    legacy = LEGACY_RE.match(t)
    if re.match(r"Notice of Removal", t, re.IGNORECASE):
        return RegexVerdict(PAIRS_ONLY)
    if re.match(r"Binance Futures Will Delist", t, re.IGNORECASE):
        return RegexVerdict(FUTURES_ONLY)
    m = SPOT_RE.match(t)
    if m:
        v = RegexVerdict(SPOT_DELIST, split_symbols(m.group(1)), legacy_match=bool(legacy))
        st = _STOP_RE.search(body)
        v.spot_stop_ms = utc_ms(st.group(1)) if st else None
        if v.spot_stop_ms is None:
            v.spot_stop_ms = utc_ms(m.group(2) + " 03:00")
            v.stop_assumed = True
        se = _SETTLE_RE.search(body)
        v.perp_settle_ms = utc_ms(se.group(1)) if se else None
        return v
    # 「Binance Will Delist UTK and …」のように、日付で終わらない題名。当日に交換・停止する別種とみなす
    if re.match(r"Binance Will Delist ", t):
        return RegexVerdict(SAME_DAY_OTHER)
    return RegexVerdict(OTHER)
