"""
okxlimit の数字を Prometheus の形式で出す (Grafana で見る。deploy/monitoring/)。
127.0.0.1 でだけ待ち受ける。鍵や署名は出さない (指値・見積もり・状態だけ)
"""

from __future__ import annotations

import time
from typing import Callable, Sequence

from tbf.okxlimit.order import FILLED_STATE, LIVE, PAPER, STOPPED_STATE, SUBMITTED, UNSURE, WATCH, Engine, from_raw, prices
from tbf.promtext import serve  # noqa: F401  (__main__ とテストがここから使う)

STATES = (WATCH, SUBMITTED, UNSURE, FILLED_STATE, STOPPED_STATE)


def _esc(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def render(
    engines: list[Engine], send: bool, poll_interval_sec: float, now: Callable[[], float] = time.time, configured: bool = True,
    books: Sequence = (),
) -> str:
    lines: list[str] = []

    def metric(name: str, help_: str, typ: str, rows: list[tuple[dict, float]]) -> None:
        lines.append(f"# HELP {name} {help_}")
        lines.append(f"# TYPE {name} {typ}")
        for labels, value in rows:
            lab = ",".join(f'{k}="{_esc(str(v))}"' for k, v in labels.items())
            lines.append(f"{name}{{{lab}}} {value}" if lab else f"{name} {value}")

    metric("okxlimit_up", "okxlimit が動いている", "gauge", [({}, 1)])
    metric("okxlimit_configured", "1 なら API キーがある。0 は鍵待ち (何もしていない)", "gauge", [({}, 1 if configured else 0)])
    metric("okxlimit_send_enabled", "1 なら本当に注文する指値 (mode = live) が 1 つ以上ある。0 は全部 paper", "gauge", [({}, 1 if send else 0)])
    metric("okxlimit_poll_interval_seconds", "見積もりを見に行く間隔", "gauge", [({}, poll_interval_sec)])
    metric("okxlimit_scrape_timestamp_seconds", "この数字を作った時刻", "gauge", [({}, round(now(), 3))])

    state_rows, info_rows, signed, limit, quoted, gap, last, errs = [], [], [], [], [], [], [], []
    p_limit, p_signed, p_quoted, sub_total, subs, below = [], [], [], [], [], []
    legs = {id(e) for b in books for e in b.engines}
    for e in engines:
        # mode は「今ほんとうに注文するか」。Grafana は本番と paper でページを分ける (deploy/monitoring/grafana/dashboards/)
        o = {"order": e.cfg.name, "mode": LIVE if e.signer is not None else PAPER}
        cur = e.state["state"]
        state_rows += [({**o, "state": s}, 1 if s == cur else 0) for s in STATES]
        errs.append((o, e.errors))
        # Solana の指値だけが立てる (tbf/okxlimit/solana.py)。EVM はいつも 0
        below.append((o, 1 if getattr(e, "below_limit", False) else 0))
        sub_total.append((o, e.store.submissions_total(e.cfg.name)))
        # ドライランの履歴は seq の頭に d を付ける (本物と番号がぶつからないように)。結果は dry_run
        hist = [(h, str(h["seq"])) for h in e.store.history(e.cfg.name)]
        hist += [(h, f"d{h['seq']}") for h in e.store.history(e.cfg.name, dry=True)]
        for h, seq in hist:
            # orderUid は頭だけ出す (全体にはウォレットのアドレスが入っていることがある)。seq が指値ごとの通し番号
            labels = {**o, "seq": seq, "uid": str(h.get("uid") or "")[:10], "result": h.get("result", "")}
            labels.update({k: f"{h[k]:.8g}" for k in ("limit_price", "signed_price") if h.get(k) is not None})
            subs.append((labels, h["at"]))
        look = e.last_look
        if look is None:
            continue
        info_rows.append(({**o, "chain": e.cfg.chain, "sell": look.sell_symbol, "buy": look.buy_symbol}, 1))
        need = from_raw(look.need_raw, look.buy_decimals)
        got = from_raw(look.signed_min_raw, look.buy_decimals)
        signed.append((o, float(got)))
        limit.append((o, float(need)))
        quoted.append((o, float(from_raw(look.quoted_raw, look.buy_decimals))))
        if need:
            gap.append((o, round(float((got / need - 1) * 100), 6)))
        pr = prices(e.cfg, look)
        for rows, v in ((p_limit, pr.limit), (p_signed, pr.signed), (p_quoted, pr.quoted)):
            if v is not None:
                rows.append((o, float(v)))
        # books の指値は、わざと休むことがある (解消中の買い・持ち高が無いときの売り)。見積もりの時刻は book ごとに出す
        if e.last_quote_at is not None and id(e) not in legs:
            last.append((o, round(e.last_quote_at, 3)))

    metric("okxlimit_order_state", "指値の状態 (今の状態だけ 1)", "gauge", state_rows)
    metric("okxlimit_order_info", "指値のチェーンとトークン", "gauge", info_rows)
    metric("okxlimit_order_signed_min_receive", "署名する最低受取量 (買うトークンの枚数)", "gauge", signed)
    metric("okxlimit_order_limit_receive", "指値 = 受け取りたい量の下限 (買うトークンの枚数)", "gauge", limit)
    metric("okxlimit_order_quoted_receive", "見積もりの受取量 (目安)", "gauge", quoted)
    metric("okxlimit_order_gap_percent", "最低受取量が指値からどれだけ離れているか。0 以上で指値に届いている", "gauge", gap)
    price_help = "向きは指値の書き方に合わせる (max_price・min_receive は買うトークン 1 枚に払う量、min_price は売るトークン 1 枚で受け取る量)"
    metric("okxlimit_order_limit_price", f"指値の値段。{price_help}", "gauge", p_limit)
    metric("okxlimit_order_signed_price", "署名する最低受取量を値段に直したもの。これが指値に届くと注文が出る", "gauge", p_signed)
    metric("okxlimit_order_quoted_price", "見積もりの値段 (目安)", "gauge", p_quoted)
    metric("okxlimit_order_submissions_total", "注文を出した回数 (出し直しを含む。再起動しても続く)", "counter", sub_total)
    metric(
        "okxlimit_submission_timestamp_seconds",
        "出した注文 1 件ごと (新しい方から 50 件)。値は出した時刻、ラベルに指値と出したときの値段、結果 (pending / filled / expired / no_fill / insufficient / cancelled / unsure / dry_run = ドライランで本番なら出していた / failed = Solana の取引がチェーンに載って失敗した / below_limit = Solana で約定したが指値より悪かった)",
        "gauge", subs,
    )
    metric("okxlimit_order_last_quote_timestamp_seconds", "最後に見積もりが取れた時刻", "gauge", last)
    metric("okxlimit_order_errors_total", "起動してからのエラーの回数", "counter", errs)
    metric(
        "okxlimit_order_below_limit",
        "1 なら、約定したが受取量が指値か最低受取量を下回った (Solana。あってはならない。その指値は止まっている)", "gauge", below,
    )

    # [[books]] (tbf/okxlimit/book.py): 持ち高と損益。額は quote (払うトークン) の枚数
    b_base, b_value, b_price, b_pnl, b_spent, b_got, b_unw, b_max, b_fills, b_errs, b_last = [], [], [], [], [], [], [], [], [], [], []
    for b in books:
        o, s = {"book": b.cfg.name, "mode": LIVE if b.buy.signer is not None else PAPER}, b.snapshot()
        b_base.append((o, float(s["base"])))
        b_spent.append((o, float(s["spent"])))
        b_got.append((o, float(s["got"])))
        b_unw.append((o, 1 if s["unwinding"] else 0))
        b_max.append((o, float(b.cfg.max_position)))
        b_errs.append((o, b.errors))
        quoted_at = [e.last_quote_at for e in b.engines if e.last_quote_at is not None]
        if quoted_at:
            b_last.append((o, round(max(quoted_at), 3)))
        b_fills += [({**o, "kind": k}, int(s["fills"].get(k, 0))) for k in ("buy", "spike", "unwind")]
        for rows, key in ((b_value, "value"), (b_price, "price"), (b_pnl, "pnl")):
            if s[key] is not None:
                rows.append((o, float(s[key])))
    if books:
        metric("okxlimit_book_position_base", "持ち高 (この道具が買って、まだ売っていない枚数)", "gauge", b_base)
        metric("okxlimit_book_position_value", "持ち高を今の値段で quote に直したもの", "gauge", b_value)
        metric("okxlimit_book_max_position", "持ち高の上限 (超えたら買いを止めて解消する)", "gauge", b_max)
        metric("okxlimit_book_price", "今の値段 (base 1 枚 = quote 何枚)", "gauge", b_price)
        metric("okxlimit_book_unwinding", "1 なら持ち高を解消している (買いは止めている)", "gauge", b_unw)
        metric("okxlimit_book_spent_total", "買いに払った quote の合計", "counter", b_spent)
        metric("okxlimit_book_received_total", "売って受け取った quote の合計 (最低受取量で数える)", "counter", b_got)
        metric("okxlimit_book_pnl", "損益 = 受け取った - 払った + 残りの持ち高の今の値打ち", "gauge", b_pnl)
        metric("okxlimit_book_fills_total", "約定した回数。kind: buy = 買い、spike = 上のヒゲで売り、unwind = 解消の売り", "counter", b_fills)
        metric("okxlimit_book_last_quote_timestamp_seconds", "最後に見積もりが取れた時刻 (2 本の指値の新しい方)", "gauge", b_last)
        metric("okxlimit_book_errors_total", "起動してからのエラーの回数", "counter", b_errs)
    return "\n".join(lines) + "\n"
