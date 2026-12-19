"""Paper ledger for the first spot pump after a Monitoring Tag addition."""

import re
from statistics import median

MIN = 60_000
HOUR = 60 * MIN
WINDOW = 30 * 24 * HOUR
LEVERAGE = 2
ALLOCATION = 0.10
COST = 0.0035
STOP_SLIP = 0.02


def additions(title):
    """Coins newly tagged by a Monitoring Tag title.

    Returns (coins, rejected). Tokens that do not look like a ticker are
    returned in rejected instead of raising, so one odd title cannot stop
    the scan of every other coin.
    """
    match = re.search(
        r"Monitoring Tag to (?:Include )?(.+?)(?:,? (?:and )?Remove | on 20\d\d-|$)",
        title,
        re.IGNORECASE,
    )
    if not match:
        return [], []
    text = re.sub(r"\s+(?:and|&)\s+", ",", match[1])
    tokens = [c.strip() for c in text.split(",") if c.strip()]
    coins = [c for c in tokens if re.fullmatch("[A-Z0-9]{1,20}", c)]
    return coins, [c for c in tokens if c not in coins]


def first_pump(bars, tag, now):
    """Use completed UTC hours only. Require an unbroken lookback."""
    start = ((tag + HOUR - 1) // HOUR) * HOUR
    stop = min(now // HOUR * HOUR, tag + WINDOW)
    by_time = {k[0]: k for k in bars}
    for t in range(start, stop - HOUR + 1, HOUR):
        if t not in by_time:
            raise ValueError("missing signal candle")
        k = by_time[t]
        if float(k[1]) <= 0 or float(k[4]) < 1.15 * float(k[1]):
            continue
        volumes = [
            float(by_time[i][7]) for i in range(t - 168 * HOUR, t, HOUR) if i in by_time
        ]
        if len(volumes) < 168:
            continue
        base = median(volumes)
        if base > 0 and float(k[7]) >= 10 * base:
            return t + HOUR
    return None


def initial(capital):
    return {
        "capital": capital,
        "balance": capital,
        "high_water": capital,
        "max_dd": 0,
        "positions": {},
        "used": {},
        "history": [],
    }


def equity(book):
    return book["balance"] + sum(
        p["qty"] * (p["mark"] - p["entry"]) for p in book["positions"].values()
    )


def enter(book, symbol, tag, signal, now, price):
    if book["used"].get(symbol, -1) >= tag:
        return
    if not (tag <= signal <= tag + WINDOW and signal <= now < signal + MIN):
        if signal < now:
            book["used"][symbol] = tag
        return
    if not 0 < price < float("inf"):
        raise ValueError("bad entry price")
    book["used"][symbol] = tag
    positions = book["positions"]
    margin = equity(book) * ALLOCATION
    free = min(equity(book), book["balance"]) - sum(
        p["margin"] for p in positions.values()
    )
    if symbol in positions or margin <= 0 or free < margin * (1 + LEVERAGE * COST):
        book["history"].append({"symbol": symbol, "time": now, "action": "skip"})
        return
    size = margin * LEVERAGE
    book["balance"] -= size * COST
    positions[symbol] = {
        "entry": price,
        "qty": size / price,
        "margin": margin,
        "peak": price,
        "stop": price * 0.85,
        "mark": price,
        "opened": now,
        "funding": 0,
        "funded": now,
        "next_bar": (now + MIN - 1) // MIN * MIN,
    }
    book["history"].append(
        {
            "action": "long",
            "symbol": symbol,
            "time": now,
            "price": price,
            "margin": margin,
            "notional": size,
            "signal": signal,
            "tag": tag,
        }
    )


def close(book, symbol, price, now, reason):
    p = book["positions"].pop(symbol)
    fill = price * (1 - STOP_SLIP) if reason == "stop" else price
    gain = (fill - p["entry"] - COST * fill) * p["qty"]
    book["balance"] += gain
    book["history"].append(
        {
            "action": reason,
            "symbol": symbol,
            "time": now,
            "price": fill,
            "pnl": gain + p["funding"] - p["entry"] * p["qty"] * COST,
        }
    )


def fund(book, symbol, rates, through):
    p = book["positions"][symbol]
    for r in sorted(rates, key=lambda x: x["fundingTime"]):
        if p["funded"] < r["fundingTime"] <= through:
            try:
                mark = float(r["markPrice"])
            except (TypeError, ValueError):
                mark = 0
            if not 0 < mark < float("inf"):
                mark = p["mark"]
            change = -p["qty"] * mark * float(r["fundingRate"])
            p["funding"] += change
            book["balance"] += change
            p["funded"] = r["fundingTime"]


def update(book, symbol, now, price, bars, rates, delist=None):
    p = book["positions"][symbol]
    for k in bars:
        t = k[0]
        if t < p["next_bar"] or t + MIN > now:
            continue
        if t != p["next_bar"]:
            raise ValueError("gap in minute data")
        fund(book, symbol, rates, t)
        o, h, l, c = map(float, k[1:5])
        if delist and t >= delist:
            # Announcement seen late: fill at the live quote below, never at
            # an older candle that was already in the past when we noticed.
            break
        line = max(p["stop"], 0.70 * o)
        if l <= line:
            return close(book, symbol, min(o, line), t + MIN, "stop")
        p["peak"] = max(p["peak"], h)
        p["stop"] = max(line, p["peak"] * 0.70)
        if c <= p["stop"]:
            return close(book, symbol, p["stop"], t + MIN, "stop")
        p["next_bar"] = t + MIN
    fund(book, symbol, rates, now)
    p["mark"] = price
    # The first partial candle includes pre-entry trades. Only use sampled
    # quotes for it. Later highs come from completed candles so an earlier
    # low cannot hit a stop raised by a later tick within that same candle.
    if now < p["next_bar"]:
        p["peak"] = max(price, p["peak"])
        p["stop"] = max(p["stop"], p["peak"] * 0.7)
    if delist and delist <= now:
        close(book, symbol, price, now, "delist")
    elif price <= p["stop"]:
        close(book, symbol, price, now, "stop")


def metrics(book):
    value = equity(book)
    book["high_water"] = max(book["high_water"], value)
    dd = value / book["high_water"] - 1
    book["max_dd"] = min(book["max_dd"], dd)
    book["metrics"] = {
        "equity": value,
        "pnl": value - book["capital"],
        "drawdown": dd,
        "max_drawdown": book["max_dd"],
    }
    return book["metrics"]
