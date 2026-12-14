"""okxlimit の [[books]]: 相場に付いていく指値を両側に置き、持ち高が偏ったら少しずつ解消する。API は偽物"""

from decimal import Decimal

import pytest

from tbf.okxlimit import metrics
from tbf.okxlimit.book import Book, BookConfig, parse_books
from tbf.okxlimit.order import FILLED_STATE, SUBMITTED, WATCH, Look, OrderConfig, StateStore, load_config, need_from_market

WALLET = "0x5b38da6a701c568545dcfcb03fcb875f56beddc4"
USDC, PAXG = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48", "0x45804880de22913dafe09f4980848ece6ecbaf78"
NOW = 1_800_000_000.0
CFG = BookConfig(
    name="paxg", chain=1, base=PAXG, quote=USDC, base_decimals=18, quote_decimals=6,
    quote_amount=Decimal("100"), premium_percent=Decimal("2"), max_position=Decimal("250"), unwind_to=Decimal("120"),
    unwind_slice=Decimal("50"), unwind_interval_sec=600,
)


class FakeApi:
    """値段 (1 PAXG = price USDC) から見積もりを作る。注文は fill() で約定させるまで受付済みのまま"""

    def __init__(self, clock, price=4000):
        self.clock, self.price = clock, Decimal(price)
        self.created, self.status = [], {}
        self.fail_buy_quotes = False

    async def intent_quote(self, chain, sell, buy, sell_raw, wallet, slippage, expiration):
        if sell == USDC:
            if self.fail_buy_quotes:
                raise RuntimeError("quote down")
            quoted = int(Decimal(sell_raw) * 10**12 / self.price)
            sym, dec = ("USDC", "PAXG"), ("6", "18")
        else:
            quoted = int(Decimal(sell_raw) * self.price / 10**12)
            sym, dec = ("PAXG", "USDC"), ("18", "6")
        signed = int(quoted * (1 - Decimal(slippage) / 100))
        msg = {
            "appData": "0x" + "ab" * 32, "commissionInfos": [], "fromTokenAddress": sell, "toTokenAddress": buy,
            "owner": WALLET, "receiver": WALLET, "fromTokenAmount": str(sell_raw), "toTokenAmount": str(signed),
            "validTo": int(self.clock()) + expiration,
        }
        return {
            "quoteId": "1",
            "fromToken": {"decimal": dec[0], "tokenSymbol": sym[0]},
            "toToken": {"decimal": dec[1], "tokenSymbol": sym[1]},
            "toTokenAmount": str(quoted),
            "signData": {"primaryType": "Order", "domain": {"chainId": 1, "verifyingContract": "0x" + "11" * 20}, "types": {}, "message": msg},
        }

    async def create_order(self, chain, q, signature):
        uid = f"0xuid{len(self.created) + 1}"
        self.created.append({"uid": uid, **q["signData"]["message"]})
        self.status[uid] = 3
        return uid

    async def order_status(self, uid):
        return {"status": self.status[uid]}

    def live(self, sell):
        return [o for o in self.created if o["fromTokenAddress"] == sell and self.status[o["uid"]] == 3]

    def fill(self, sell):
        (o,) = self.live(sell)
        self.status[o["uid"]] = 1
        return o


class FakeSigner:
    address = WALLET

    def sign_typed_data(self, sign_data):
        return "0xsig"


def make(tmp_path, cfg=CFG, send=True, price=4000):
    clock = {"t": NOW}
    api = FakeApi(lambda: clock["t"], price)
    logs = []
    book = Book(cfg, WALLET, api, StateStore(tmp_path / "state.json"), FakeSigner() if send else None, logs.append, lambda: clock["t"])
    return book, api, clock, logs


async def steps(book, clock, n=1, dt=10):
    for _ in range(n):
        await book.step()
        clock["t"] += dt


async def buy_once(book, api, clock):
    """買いを 1 回約定させて、帳簿に付くまで回す"""
    if not api.live(USDC):
        await steps(book, clock, 2)
    o = api.fill(USDC)
    await steps(book, clock, 2)
    return o


# --- 設定 ---


def test_example_config_has_book():
    cfg = load_config("okxlimit.toml")
    (b,) = cfg.books
    assert b.leg_names == ("paxg-buy", "paxg-sell") and b.unwind_to < b.max_position
    assert b.buy_leg().resting and b.buy_leg().premium_percent == Decimal("2")


def test_books_only_config_and_name_clash(tmp_path):
    book = '[[books]]\nname = "x"\nchain = 1\nbase = "%s"\nquote = "%s"\nbase_decimals = 18\nquote_decimals = 6\n' % (PAXG, USDC)
    book += 'quote_amount = "100"\npremium_percent = "2"\nmax_position = "300"\nunwind_slice = "50"\n'
    p = tmp_path / "c.toml"
    p.write_text(f'wallet = "{WALLET}"\n' + book)
    cfg = load_config(p)
    assert not cfg.orders and cfg.books[0].unwind_to == Decimal("150")
    order = f'[[orders]]\nname = "x-buy"\nchain = 1\nsell = "{USDC}"\nbuy = "{PAXG}"\nsell_amount = "1"\nmax_price = "1"\n'
    p.write_text(f'wallet = "{WALLET}"\n' + order + book)
    with pytest.raises(ValueError):
        load_config(p)


@pytest.mark.parametrize("over", [{"unwind_to": "300"}, {"premium_percent": "0"}, {"quote_amount": "-1"}, {"base": USDC}])
def test_bad_book_is_rejected(over):
    raw = dict(
        name="x", chain=1, base=PAXG, quote=USDC, base_decimals=18, quote_decimals=6, quote_amount="100", premium_percent="2",
        max_position="300", unwind_slice="50",
    )
    with pytest.raises(ValueError):
        parse_books([{**raw, **over}])


def test_orders_cannot_use_market_following_without_resting():
    with pytest.raises(ValueError):
        OrderConfig(name="a", chain=1, sell=USDC, buy=PAXG, sell_amount=Decimal(1), premium_percent=Decimal(2)).validate()
    with pytest.raises(ValueError):
        OrderConfig(name="a", chain=1, sell=USDC, buy=PAXG, sell_amount=Decimal(1), at_market=True, max_price=Decimal(1)).validate()


# --- 指値の基準 ---


def look(sell_raw, quoted_raw):
    return Look(sell_raw, quoted_raw, quoted_raw, 0, 6, 18, "USDC", "PAXG")


def test_premium_uses_better_of_two_quotes():
    leg = CFG.buy_leg()
    assert need_from_market(leg, 1000, 100, None) == 1020
    # 見積もりを取った瞬間だけ高値に飛んでいた (受取量が少ない) -> 1 つ前の値段を基準にする
    assert need_from_market(leg, 950, 100, look(100, 1000)) == 1020
    # 逆に今の方が良ければ今を基準にする。売る量が違っても、量あたりで比べる
    assert need_from_market(leg, 1100, 100, look(50, 500)) == 1122


def test_unwind_skips_a_sudden_drop():
    leg = CFG.sell_leg(Decimal(1), "unwind")  # 余裕 0.5%、見送る大きさは拾う大きさの半分 = 1%
    assert leg.jump_guard_percent == Decimal(1)
    # 前と同じ値段: OKX の最低受取量 (見積もり - 0.5%) で足りる
    assert need_from_market(leg, 100_000, 100, look(100, 100_000)) <= 99_500
    # 前より 3% 安い: 足りない (この回は見送る)
    assert need_from_market(leg, 97_000, 100, look(100, 100_000)) > 97_000 * 0.995
    # 前より 0.5% 安いだけなら出す
    assert need_from_market(leg, 99_500, 100, look(100, 100_000)) <= 99_500 * 0.995


# --- 動き ---


async def test_dry_run_places_nothing(tmp_path):
    book, api, clock, logs = make(tmp_path, send=False)
    await steps(book, clock, 5)
    assert not api.created and book.base_raw == 0
    assert any("ドライラン" in x for x in logs)


async def test_buy_rests_two_percent_better_and_repeats(tmp_path):
    book, api, clock, _ = make(tmp_path)
    await book.step()
    assert not api.created  # 最初の回は値段を取るだけ
    clock["t"] += 10
    await book.step()
    (o,) = api.live(USDC)
    quoted = 100 * 10**18 // 4000
    assert int(o["fromTokenAmount"]) == 100_000_000
    assert int(o["toTokenAmount"]) == pytest.approx(quoted * 1.02, rel=1e-9) and int(o["toTokenAmount"]) >= quoted * 102 // 100
    assert not api.live(PAXG)  # 持ち高が無いので売りは出さない

    api.fill(USDC)
    clock["t"] += 10
    await book.step()  # 約定を知る
    assert book.buy.state["state"] == FILLED_STATE
    clock["t"] += 10
    await book.step()  # 帳簿に付けて、また置く
    assert book.base_raw == int(o["toTokenAmount"])
    assert book.ledger["fills"]["buy"] == 1 and book.ledger["spent_raw"] == 100_000_000
    assert len(api.live(USDC)) == 1 and book.buy.state["state"] == SUBMITTED

    # 売りは、買った分だけを 2% 上に置く
    clock["t"] += 10
    await book.step()
    (s,) = api.live(PAXG)
    assert int(s["fromTokenAmount"]) <= book.base_raw
    got_at_market = Decimal(s["fromTokenAmount"]) * 4000 / 10**12
    assert int(s["toTokenAmount"]) == pytest.approx(float(got_at_market) * 1.02, rel=1e-6)


async def test_expired_order_is_replaced_at_the_new_price(tmp_path):
    book, api, clock, _ = make(tmp_path)
    await steps(book, clock, 2)
    (o1,) = api.live(USDC)
    api.price = Decimal(4100)
    api.status[o1["uid"]] = -7
    await steps(book, clock, 1)
    assert not api.live(USDC)  # 前の見積もりから 2.5% 動いた。この回は見送る
    await steps(book, clock, 1)
    (o2,) = api.live(USDC)
    assert int(o2["toTokenAmount"]) < int(o1["toTokenAmount"])  # 新しい値段の 2% 下
    # 小さな動き (0.5%) なら見送らず、良い方 (前の安い値段) を基準にする
    api.price = Decimal(4120)
    api.status[o2["uid"]] = -7
    await steps(book, clock, 1)
    (o3,) = api.live(USDC)
    assert int(o3["toTokenAmount"]) == int(o2["toTokenAmount"])


async def test_empty_quote_is_never_used_as_reference(tmp_path):
    book, api, clock, _ = make(tmp_path)
    await buy_once(book, api, clock)
    await steps(book, clock, 2)
    (s,) = api.live(PAXG)
    api.status[s["uid"]] = -7
    api.price = Decimal(0)  # 売りの見積もりが 0 を返し続ける (買いは割り算で落ちる)
    for _ in range(3):
        with pytest.raises(Exception):
            await book.step()
        clock["t"] += 10
    assert not api.live(PAXG)


async def test_restart_follows_live_orders_even_if_buy_quote_fails(tmp_path):
    book, api, clock, _ = make(tmp_path)
    await buy_once(book, api, clock)
    await steps(book, clock, 2)
    api.fill(PAXG)
    again = Book(CFG, WALLET, api, StateStore(tmp_path / "state.json"), FakeSigner(), lambda m: None, lambda: clock["t"])
    api.fail_buy_quotes = True
    with pytest.raises(RuntimeError):
        await again.step()  # 値段が取れない。それでも売りの結果は見に行く
    clock["t"] += 10
    with pytest.raises(RuntimeError):
        await again.step()
    assert again.ledger["fills"]["spike"] == 1  # 売りの約定を追って、帳簿に付けた


async def test_sell_spike_fill_reduces_position_and_counts_pnl(tmp_path):
    book, api, clock, _ = make(tmp_path)
    await buy_once(book, api, clock)
    await steps(book, clock, 2)
    s = api.fill(PAXG)
    await steps(book, clock, 2)
    led = book.ledger
    assert led["fills"]["spike"] == 1 and led["got_raw"] == int(s["toTokenAmount"])
    snap = book.snapshot()
    # 2% 下で買って 2% 上で売った。残りは端数だけ
    assert snap["pnl"] > Decimal("3.9") and snap["value"] < 3  # 残りは 2 USDC ぶんほど (次の回にまた売りに出る)


async def test_unwinds_slowly_when_position_is_too_big(tmp_path):
    book, api, clock, logs = make(tmp_path)
    for _ in range(3):  # 100 USDC を 3 回 (値打ちは 1 回 102 ほど)。3 回目で上限 250 を超える
        await buy_once(book, api, clock)
        for o in api.live(PAXG):  # 売りは約定させない
            api.status[o["uid"]] = -7
    await steps(book, clock, 1)
    assert book.ledger["unwinding"] and any("少しずつ解消" in x for x in logs)
    # 買いは、出ていた分が切れたらもう出さない
    for o in api.live(USDC):
        api.status[o["uid"]] = -7
    await steps(book, clock, 3)
    assert not api.live(USDC)

    sold = []
    for _ in range(40):
        for o in api.live(PAXG):
            if int(o["toTokenAmount"]) < Decimal(o["fromTokenAmount"]) * 4000 / 10**12:
                # 今の値段の注文 = 解消。約定させる
                api.status[o["uid"]] = 1
                sold.append((clock["t"], o))
            else:
                api.status[o["uid"]] = -7  # 2% 上の置きっぱなしは約定しない
        await steps(book, clock, 1, dt=60)
        if not book.ledger["unwinding"]:
            break
    assert not book.ledger["unwinding"]
    # 1 回 50 USDC ぶんずつ、10 分以上空けて売った
    assert len(sold) >= 3
    for (t0, _), (t1, o) in zip(sold, sold[1:]):
        assert t1 - t0 >= 600
        assert Decimal(o["fromTokenAmount"]) * 4000 / 10**18 == pytest.approx(50, rel=1e-6)
    assert book.snapshot()["value"] <= Decimal("120")
    assert book.ledger["fills"]["unwind"] == len(sold)
    # 減ったら買いを再開する
    await steps(book, clock, 2)
    assert len(api.live(USDC)) == 1


async def test_unwind_waits_out_a_one_tick_drop(tmp_path):
    cfg = BookConfig(**{**CFG.__dict__, "max_position": Decimal("90"), "unwind_to": Decimal("10"), "unwind_interval_sec": 0})
    book, api, clock, _ = make(tmp_path, cfg)
    await buy_once(book, api, clock)
    for o in api.live(PAXG):
        api.status[o["uid"]] = -7
    n = len(api.created)
    api.price = Decimal(3800)  # 一瞬 5% 下げた
    await steps(book, clock, 1)
    assert not api.live(PAXG) and len(api.created) == n + 0  # 見送る
    api.price = Decimal(4000)
    await steps(book, clock, 2)
    (o,) = api.live(PAXG)
    assert int(o["toTokenAmount"]) >= Decimal(o["fromTokenAmount"]) * 4000 / 10**12 * Decimal("0.99")


async def test_fill_is_counted_once_even_if_restarted(tmp_path):
    book, api, clock, _ = make(tmp_path)
    await steps(book, clock, 2)
    o = api.fill(USDC)
    await steps(book, clock, 1)
    assert book.buy.state["state"] == FILLED_STATE
    book._harvest()
    held = book.base_raw
    assert held == int(o["toTokenAmount"])
    # 帳簿を書いたあと、指値を見張りに戻す前に落ちたことにする
    st = {"state": FILLED_STATE, "order_uid": o["uid"], "sell_raw": 100_000_000, "min_raw": held}
    book.store.put("paxg-buy", **st)
    again = Book(CFG, WALLET, api, StateStore(tmp_path / "state.json"), FakeSigner(), lambda m: None, lambda: clock["t"])
    again._harvest()
    assert again.base_raw == held and again.buy.state["state"] == WATCH


async def test_sell_keeps_going_when_buy_side_fails(tmp_path):
    book, api, clock, _ = make(tmp_path)
    await buy_once(book, api, clock)
    await steps(book, clock, 2)
    assert api.live(PAXG)
    for o in api.live(USDC) + api.live(PAXG):
        api.status[o["uid"]] = -7
    api.fail_buy_quotes = True
    with pytest.raises(RuntimeError):
        await book.step()
    assert api.live(PAXG)  # 買いの見積もりが取れなくても、売りは出し直している


async def test_metrics_show_position_and_pnl(tmp_path):
    book, api, clock, _ = make(tmp_path)
    await buy_once(book, api, clock)
    text = metrics.render(book.engines, True, 10, now=lambda: clock["t"], books=[book])
    assert 'okxlimit_book_position_base{book="paxg",mode="live"}' in text
    assert 'okxlimit_book_fills_total{book="paxg",mode="live",kind="buy"} 1' in text
    assert 'okxlimit_book_pnl{book="paxg",mode="live"}' in text
    assert 'okxlimit_order_state{order="paxg-buy",mode="live",state="submitted"} 1' in text
    # books の指値は、見積もりが古いアラート (指値ごと) に出さない
    assert "okxlimit_order_last_quote_timestamp_seconds{" not in text
    assert 'okxlimit_book_last_quote_timestamp_seconds{book="paxg",mode="live"}' in text


# --- 本番か paper か (okxlimit.toml の mode) ---


def test_mode_defaults_to_paper_and_only_wbnb_is_live():
    cfg = load_config("okxlimit.toml")
    # リポジトリの設定を live にするのは、人間が明示的に指示したときだけ
    assert cfg.live_names == ["buy-wbnb"]
    (order,) = [order for order in cfg.orders if order.name == "buy-wbnb"]
    # 置きっぱなしは Agentic Wallet に預ける (Intent の resting は OKX に断られる)。EVM の秘密鍵は要らない
    assert (order.chain, order.venue, order.resting) == (56, "agentic", False)
    assert (order.side, order.offset_percent, order.max_price) == ("buy", Decimal("1"), None)
    assert cfg.live_agentic_names == ["buy-wbnb"] and cfg.live_evm_names == []
    # Solana の Agentic Wallet の指値は、Solana 用の鍵も歯止めの設定も要らない (アドレスは大文字小文字のまま)
    (sol,) = [o for o in cfg.orders if o.name == "buy-paxg-sol"]
    assert (sol.mode, sol.venue, sol.chain) == ("paper", "agentic", 501) and sol.buy == "5GgRAEmv8ZxF2PR5hY72Qs5x1bnQ6UK2RbTPoqJ3wSwW"
    assert "buy-paxg-sol" not in cfg.live_solana_names
    assert all(b.mode == "paper" for b in cfg.books)
    assert CFG.mode == "paper" and CFG.buy_leg().mode == "paper"
    with pytest.raises(ValueError):
        BookConfig(**{**CFG.__dict__, "mode": "prod"}).validate()


def _two_entries(tmp_path, order_mode, book_mode):
    p = tmp_path / "c.toml"
    p.write_text(
        f'wallet = "{WALLET}"\nstate_path = "{tmp_path / "s.json"}"\n'
        f'[[orders]]\nname = "o"\nchain = 1\nsell = "{USDC}"\nbuy = "{PAXG}"\nsell_amount = "1"\nmax_price = "1"\nmode = "{order_mode}"\n'
        f'[[books]]\nname = "b"\nchain = 1\nbase = "{PAXG}"\nquote = "{USDC}"\nbase_decimals = 18\nquote_decimals = 6\n'
        f'quote_amount = "100"\npremium_percent = "2"\nmax_position = "300"\nunwind_slice = "50"\nmode = "{book_mode}"\n'
    )
    return load_config(p)


def test_only_live_entries_get_the_signer(tmp_path):
    from tbf.okxlimit.__main__ import _books, _engines

    cfg = _two_entries(tmp_path, "paper", "live")
    assert cfg.live_names == ["b"]
    signer, store = FakeSigner(), StateStore(tmp_path / "s.json")
    (e,) = _engines(cfg, None, store, signer)
    (b,) = _books(cfg, None, store, signer)
    assert e.signer is None  # paper の指値は、秘密鍵があっても署名できない
    assert b.buy.signer is signer and b.sell.signer is signer
    text = metrics.render([e, *b.engines], True, 10, books=[b])
    assert 'okxlimit_order_state{order="o",mode="paper",state="watch"} 1' in text
    assert 'okxlimit_order_state{order="b-buy",mode="live",state="watch"} 1' in text
    assert 'okxlimit_book_unwinding{book="b",mode="live"} 0' in text


async def test_live_entry_without_private_key_waits_instead_of_running_as_paper(tmp_path, monkeypatch):
    import tbf.okxlimit.__main__ as m

    _two_entries(tmp_path, "paper", "live")
    for k in ("OKX_API_KEY", "OKX_SECRET_KEY", "OKX_PASSPHRASE"):
        monkeypatch.setenv(k, "x")
    monkeypatch.delenv("OKXLIMIT_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("OKXLIMIT_WALLET", raising=False)
    monkeypatch.delenv("OKXLIMIT_STATE_PATH", raising=False)
    seen = {}

    async def fake_wait(port, cfg, missing, stop=None):
        seen["missing"] = missing
        return 0

    monkeypatch.setattr(m, "_wait_unconfigured", fake_wait)
    assert await m.main(["run", "--config", str(tmp_path / "c.toml"), "--metrics-port", "18789"]) == 0
    assert seen["missing"] == ["OKXLIMIT_PRIVATE_KEY"]
