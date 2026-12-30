"""Serving the last committed snapshot must not depend on RPC availability."""
import json
import sqlite3
from contextlib import closing

from tbf.promtext import Lines
from tbf.redeempaper.engine import UNIT


EVENTS = {"SIGNAL", "PENDING", "OPEN", "CANCEL", "BLOCKED", "SKIP", "REARM",
          "WAIT", "CLOSE", "QUOTE", "DAILY", "RECHECK"}


def render(path, model):
    lines = Lines()

    def gauge(name, help_text, value, **labels):
        lines.metric("exitpaper_" + name, help_text, "gauge", [({"model": model, **labels}, value)])

    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        last = db.execute("SELECT ts,body,state,event FROM samples ORDER BY height DESC LIMIT 1").fetchone()
        error = db.execute("SELECT ts,reason FROM failures ORDER BY ts DESC,rowid DESC LIMIT 1").fetchone()
        gauge("last_success_seconds", "Timestamp of the last sampled block", last[0] if last else 0)
        gauge("last_failure_seconds", "Timestamp of the most recent retained failure", error[0] if error else 0)
        if error:
            reason = "BACKING" if error[1] == "ValueError: insufficient observed backing" else "OTHER"
            gauge("last_failure_reason", "Reason for the most recent retained failure", 1, reason=reason)
        if not last:
            return lines.text()
        gauge("last_event", "Latest recorded event", 1, event=last[3] if last[3] in EVENTS else "UNKNOWN")
        row, state = json.loads(last[1]), json.loads(last[2])
        if model == "rotation":
            gauge("open", "Waiting for simulated redemption", int("position" in state))
            signals = db.execute("SELECT COUNT(*) FROM samples WHERE event='SIGNAL'").fetchone()[0]
            gauge("signals", "Number of recorded rotation signals", signals)
            if row.get("payout"):
                gauge("discount", "Discount on redemption", 1 - 8 * UNIT / row["payout"])
            closed = db.execute("SELECT body FROM samples WHERE event='CLOSE'")
            pnl = [json.loads(x)["pnl_wei"] for x, in closed]
            gauge("closed", "Number of closed paper rotations", len(pnl))
            gauge("excess_steth", "Paper difference versus holding stETH", sum(pnl)/UNIT)
        else:
            gauge("four_usdc", "Four-leg gross quote", row["four"]/1e6)
            gauge("two_usdc", "Two-leg gross quote", row["two"]/1e6)
            gauge("advantage_usdc", "Four minus two after gas, not booked profit", row["advantage"]/1e6)
            check = db.execute(
                "SELECT ts,body FROM samples WHERE event='RECHECK' ORDER BY height DESC LIMIT 1").fetchone()
            gauge("last_recheck_seconds", "Last daily T+1 comparison", check[0] if check else 0)
            if check:
                result = json.loads(check[1])
                confirmed = [({"model": model, "legs": n}, int(result["confirmed" + n]))
                             for n in ("4", "2") if isinstance(result.get("confirmed" + n), bool)]
                if confirmed:
                    lines.metric("exitpaper_confirmed", "Passed both daily quotes at last recheck", "gauge", confirmed)
    return lines.text()
