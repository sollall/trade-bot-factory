"""8 stETH → ETH → mETH → redemption → stETH. Values in wei."""
from tbf.redeempaper.chain import (
    METH, ORACLE, PAUSER, QUEUE, STAKING, STETH, STETH_POOL, WETH,
    call, full_quote, uni,
)
from tbf.redeempaper.engine import UNIT

SIZE = 8 * UNIT
CONFIRM = 4
WAIT = 7200


def curve(i, amount):
    return call(STETH_POOL, "get_dy(int128,int128,uint256)", i, 1 - i, amount)


def quote(block, state):
    position = state.get("position")
    calls = {
        "queue": call(STAKING, "unstakeRequestsManager()"),
        "pauser": call(STAKING, "pauser()"),
        "oracle": call(QUEUE, "oracle()"),
        "paused": call(PAUSER, "isUnstakeRequestsAndClaimsPaused()"),
        "stopped": call(STETH, "isStopped()"),
        "price": call(STETH, "getPooledEthByShares(uint256)", UNIT),
        "requested": call(QUEUE, "latestCumulativeETHRequested()"),
        "funded": call(QUEUE, "allocatedETHForClaims()"),
        "lag": call(QUEUE, "numberOfBlocksToFinalize()"),
        "record": call(ORACLE, "latestRecord()"),
    }
    if position:
        calls["restore"] = curve(0, position["payout"])
    else:
        calls.update(sell=curve(1, SIZE), minimum=call(STAKING, "minimumUnstakeBound()"))
    q = block.batch(calls)
    if [q[k][0] for k in ("queue", "pauser", "oracle")] != [
        int(a, 16) for a in (QUEUE, PAUSER, ORACLE)
    ]:
        raise ValueError("unexpected Mantle contracts")
    row = dict(height=block.height, fee=block.fee + 10**9, price=q["price"][0],
               requested=q["requested"][0], funded=q["funded"][0],
               lag=q["lag"][0], final=q["record"][1], paused=bool(q["paused"][0] or q["stopped"][0]))
    if not row["price"] or not 0 < row["final"] <= block.height:
        raise ValueError("invalid staking data")
    if row["paused"]:
        return row
    if position:
        row["restore"] = q["restore"][0]
    else:
        row["sell"] = q["sell"][0]
        tokens = full_quote(block.batch({"buy": uni(WETH, METH, row["sell"])})["buy"])
        row.update(tokens=tokens, minimum=q["minimum"][0],
                   payout=block.one(STAKING, "mETHToETH(uint256)", tokens))
    return row


def advance(state, row):
    """Only mutate the caller's working copy. Never release a position on failure."""
    h = row["height"]
    pos = state.get("position")
    if pos:
        if (row["paused"] or h < pos["height"] + WAIT
                or row["final"] < pos["height"] + row["lag"]
                or row["funded"] < pos["requested"] + pos["payout"]
                or not row.get("restore")):
            return "WAIT"
        held = SIZE * row["price"] // pos["price"]
        gas = 800_000 * pos["fee"] + 300_000 * row["fee"]
        row.update(held=held, gas=gas, entry=pos["height"],
                   pnl_wei=row["restore"] - held - gas - SIZE * 50 // 10_000)
        state.pop("position")
        state["rearm"] = True
        return "CLOSE"

    signal = state.pop("signal", None)
    if (row["paused"] or h - row["final"] > 14_400
            or row["tokens"] < row["minimum"] or not row["sell"] or not row["payout"]):
        return "CANCEL" if signal else "BLOCKED"
    if row["payout"] * 98 < SIZE * 100:
        state.pop("rearm", None)
        return "CANCEL" if signal else "SKIP"
    if state.get("rearm"):
        return "REARM"
    if signal and h == signal + CONFIRM:
        state["position"] = row.copy()
        return "OPEN"
    if signal and h < signal + CONFIRM:
        state["signal"] = signal
        return "PENDING"
    state["signal"] = h
    return "SIGNAL"
