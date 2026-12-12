"""OKX DEX の指値の Solana 版 (tbf/okxlimit/solana.py)。OKX の API も Solana の RPC も偽物 (ネットワークに出ない)。
鍵はテストのたびに使い捨てを作る (固定の鍵を書かない)"""

import base64
import json
from dataclasses import replace
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

import pytest
from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import Message, MessageV0
from solders.system_program import TransferParams, transfer
from solders.transaction import Transaction, VersionedTransaction

from tbf.okxlimit import metrics
from tbf.okxlimit.client import Credentials, OkxDex
from tbf.okxlimit.order import FILLED_STATE, STOPPED_STATE, SUBMITTED, UNSURE, WATCH, OrderConfig, StateStore, load_config
from tbf.okxlimit.solana import (
    DEAD_MARGIN_BLOCKS,
    MAX_CHAIN_FAILS,
    NATIVE_SOL,
    WSOL,
    RpcError,
    SolanaEngine,
    SolanaRpc,
    SolanaSigner,
    b58decode,
    check_swap,
    check_tx,
    decode_tx,
    read_fill,
)

USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
# USDC 10 枚で wSOL を買う。1 wSOL = 20 USDC 以下 -> 最低 0.5 wSOL (500_000_000)
CFG = OrderConfig(name="sol", chain=501, sell=USDC, buy=WSOL, sell_amount=Decimal("10"), max_price=Decimal("20"), sell_decimals=6)
NEED = 500_000_000
NOW = 1_800_000_000.0
LAST_VALID = 1000
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58encode(raw: bytes) -> str:
    n, out = int.from_bytes(raw, "big"), ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\x00"))) + out


def make_tx(payer: Keypair, kind: str = "v0", extra_signer: Keypair | None = None) -> VersionedTransaction:
    """スワップの代わりの、署名前の取引 (中身は送金 1 つ)。署名の欄は空のまま (OKX が返す形)"""
    ixs = [transfer(TransferParams(from_pubkey=payer.pubkey(), to_pubkey=Keypair().pubkey(), lamports=5))]
    if extra_signer is not None:
        ixs.append(transfer(TransferParams(from_pubkey=extra_signer.pubkey(), to_pubkey=payer.pubkey(), lamports=1)))
    old = Hash.new_unique()
    if kind == "legacy":
        return VersionedTransaction.from_bytes(bytes(Transaction.new_unsigned(Message.new_with_blockhash(ixs, payer.pubkey(), old))))
    msg = MessageV0.try_compile(payer.pubkey(), ixs, [], old)
    from solders.signature import Signature

    return VersionedTransaction.populate(msg, [Signature.default()] * msg.header.num_required_signatures)


def quote(out_raw: int) -> dict:
    return {
        "fromToken": {"decimal": "6", "tokenSymbol": "USDC", "tokenContractAddress": USDC, "isHoneyPot": False},
        "toToken": {"decimal": "9", "tokenSymbol": "wSOL", "tokenContractAddress": WSOL, "isHoneyPot": False},
        "fromTokenAmount": "10000000",
        "toTokenAmount": str(out_raw),
    }


def swap_reply(wallet: str, data: str, min_raw: int = NEED + 1000, rr_over=None, tx_over=None) -> dict:
    rr = {**quote(int(min_raw / 0.995)), "priceImpactPercent": "-0.12", "tradeFee": "0.01", "estimateGasFee": "5000", **(rr_over or {})}
    tx = {"data": data, "from": wallet, "to": "Router1111111111111111111111111111111111111", "minReceiveAmount": str(min_raw), "slippagePercent": "0.5"}
    return {"routerResult": rr, "tx": {**tx, **(tx_over or {})}}


class FakeApi:
    def __init__(self, quotes, swaps=()):
        self.quotes, self.swaps = list(quotes), list(swaps)
        self.quote_calls, self.swap_calls = [], []

    async def quote(self, chain, sell, buy, sell_raw):
        self.quote_calls.append((chain, sell, buy, sell_raw))
        return self.quotes.pop(0) if len(self.quotes) > 1 else self.quotes[0]

    async def swap(self, chain, sell, buy, sell_raw, wallet, slippage):
        self.swap_calls.append((chain, sell, buy, sell_raw, wallet, slippage))
        return self.swaps.pop(0) if len(self.swaps) > 1 else self.swaps[0]

    async def intent_quote(self, *a):  # Solana では Intent 注文の API を呼ばない
        raise AssertionError("intent_quote を呼んだ")

    async def create_order(self, *a):
        raise AssertionError("create_order を呼んだ")


class FakeRpc:
    """Solana の RPC の偽物。送った取引は sent に残る。statuses は getSignatureStatuses の返事を順に"""

    def __init__(self, statuses=(), height=LAST_VALID - 100, sim=None, fee=5000, send_error=None, tx_info=None):
        self.statuses, self.height, self.sim, self.fee = list(statuses), height, sim or {"err": None, "logs": []}, fee
        self.send_error, self.tx_info = send_error, tx_info
        self.blockhash = Hash.new_unique()
        self.sent, self.simulated, self.calls = [], [], []

    async def latest_blockhash(self):
        self.calls.append("blockhash")
        self.blockhash = Hash.new_unique()  # 本物と同じく、聞くたびに新しい
        return str(self.blockhash), LAST_VALID

    async def fee_for_message(self, message_b64):
        self.calls.append("fee")
        base64.b64decode(message_b64, validate=True)
        return self.fee

    async def simulate(self, tx_b64):
        self.calls.append("simulate")
        self.simulated.append(tx_b64)
        return self.sim

    async def send(self, tx_b64):
        self.calls.append("send")
        self.sent.append(tx_b64)
        if self.send_error:
            raise self.send_error
        return str(VersionedTransaction.from_bytes(base64.b64decode(tx_b64)).signatures[0])

    async def block_height(self):
        self.calls.append("height")
        return self.height

    async def signature_status(self, sig):
        self.calls.append("status")
        return self.statuses.pop(0) if len(self.statuses) > 1 else (self.statuses[0] if self.statuses else None)

    async def transaction(self, sig):
        self.calls.append("transaction")
        if isinstance(self.tx_info, Exception):
            raise self.tx_info
        return self.tx_info


def receipt(wallet: str, usdc=(25_000_000, 15_000_000), wsol=(0, 501_234_567), fee=7000, err=None) -> dict:
    """getTransaction の返事 (encoding=json)。ウォレットの USDC が減り、wSOL が増える"""

    def bal(i, mint, amount, owner=wallet):
        return {"accountIndex": i, "mint": mint, "owner": owner, "uiTokenAmount": {"amount": str(amount), "decimals": 6}}

    return {
        "slot": 1,
        "transaction": {"message": {"accountKeys": [wallet, "Acc2", "Acc3"]}},
        "meta": {
            "err": err, "fee": fee, "preBalances": [50_000_000, 0, 0], "postBalances": [50_000_000 - fee, 0, 0],
            # ほかの人の口座 (プール) も同じミントで並ぶ。数えるのは自分のものだけ
            "preTokenBalances": [bal(1, USDC, usdc[0]), bal(2, WSOL, wsol[0]), bal(3, WSOL, 9_000_000_000, owner="Pool")],
            "postTokenBalances": [bal(1, USDC, usdc[1]), bal(2, WSOL, wsol[1]), bal(3, WSOL, 8_000_000_000, owner="Pool")],
        },
    }


OK = {"slot": 5, "confirmations": None, "err": None, "confirmationStatus": "finalized"}
FAILED = {**OK, "err": {"InstructionError": [3, {"Custom": 6001}]}}


def setup(tmp_path, quotes, rpc=None, live=True, cfg=CFG, swap=None, kind="v0", encode=b58encode):
    """使い捨ての鍵で engine を作る。swap を渡さなければ、ふつうに通る返事を用意する"""
    kp = Keypair()
    wallet = str(kp.pubkey())
    if swap is None:
        swap = swap_reply(wallet, encode(bytes(make_tx(kp, kind))))
    elif callable(swap):
        swap = swap(kp, wallet)
    api, rpc = FakeApi([quote(q) for q in quotes], [swap]), rpc or FakeRpc()
    logs, clock = [], {"t": NOW}
    signer = SolanaSigner(str(kp)) if live else None
    e = SolanaEngine(cfg, wallet, api, StateStore(tmp_path / "state.json"), signer, logs.append, lambda: clock["t"], rpc=rpc)
    return e, api, rpc, logs, kp


HIT = int((NEED + 1000) / 0.995) + 10  # 余裕 0.5% を引いても指値に届く見積もり


# --- 設定 ---


def test_example_config_has_a_paper_solana_order():
    cfg = load_config("okxlimit.toml")
    (o,) = [o for o in cfg.orders if o.chain == 501]
    # Solana のアドレスは大文字小文字を区別する。小文字にそろえていないこと
    assert (o.sell, o.buy, o.mode) == (USDC, WSOL, "paper")
    assert cfg.live_names == [] and cfg.live_solana_names == []
    # EVM の例はそのまま (小文字)
    assert cfg.orders[0].name == "buy-paxg" and cfg.orders[0].sell == cfg.orders[0].sell.lower()


def _toml(tmp_path, body: str, head: str = ""):
    p = tmp_path / "c.toml"
    p.write_text(f'{head}state_path = "{tmp_path / "s.json"}"\n{body}')
    return p


SOL_ORDER = f'[[orders]]\nname = "s"\nchain = 501\nsell = "{USDC}"\nbuy = "{WSOL}"\nsell_amount = "10"\nmax_price = "20"\n'


def test_solana_only_config_needs_no_evm_wallet(tmp_path, monkeypatch):
    for k in ("OKXLIMIT_WALLET", "OKXLIMIT_SOLANA_WALLET", "OKXLIMIT_STATE_PATH"):
        monkeypatch.delenv(k, raising=False)
    cfg = load_config(_toml(tmp_path, SOL_ORDER + 'mode = "live"\n'))
    assert cfg.wallet == "" and cfg.solana_wallet == "" and cfg.live_solana_names == ["s"] and cfg.live_evm_names == []
    wallet = str(Keypair().pubkey())
    monkeypatch.setenv("OKXLIMIT_SOLANA_WALLET", wallet)
    assert load_config(_toml(tmp_path, SOL_ORDER)).solana_wallet == wallet
    monkeypatch.setenv("OKXLIMIT_SOLANA_WALLET", "0x5b38da6a701c568545dcfcb03fcb875f56beddc4")
    with pytest.raises(ValueError, match="solana_wallet"):
        load_config(_toml(tmp_path, SOL_ORDER))


def test_evm_orders_still_need_the_evm_wallet(tmp_path, monkeypatch):
    monkeypatch.delenv("OKXLIMIT_WALLET", raising=False)
    evm = '[[orders]]\nname = "e"\nchain = 1\nsell = "0xA0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"\nbuy = "0x45804880de22913dafe09f4980848ece6ecbaf78"\nsell_amount = "1"\nmax_price = "1"\n'
    with pytest.raises(ValueError, match="wallet"):
        load_config(_toml(tmp_path, SOL_ORDER + evm))


def test_solana_refuses_resting_and_books_with_a_reason(tmp_path, monkeypatch):
    monkeypatch.delenv("OKXLIMIT_WALLET", raising=False)
    with pytest.raises(ValueError, match="Solana.*resting"):
        load_config(_toml(tmp_path, SOL_ORDER + "resting = true\n"))
    book = (
        f'[[books]]\nname = "b"\nchain = 501\nbase = "{WSOL}"\nquote = "{USDC}"\nbase_decimals = 9\nquote_decimals = 6\n'
        'quote_amount = "10"\npremium_percent = "2"\nmax_position = "30"\nunwind_slice = "5"\n'
    )
    with pytest.raises(ValueError, match=r"\[\[books\]\] は Solana"):
        load_config(_toml(tmp_path, book))


def test_bad_solana_settings_are_rejected(tmp_path, monkeypatch):
    monkeypatch.delenv("OKXLIMIT_WALLET", raising=False)
    # EVM のアドレスを Solana の指値に書いた
    with pytest.raises(ValueError, match="base58"):
        load_config(_toml(tmp_path, SOL_ORDER.replace(USDC, "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48")))
    with pytest.raises(ValueError):
        load_config(_toml(tmp_path, SOL_ORDER + 'max_price_impact_percent = "0"\n'))
    # Solana だけの設定を EVM の指値に書いたら、効いていると思い込まないように断る
    evm = '[[orders]]\nname = "e"\nchain = 1\nsell = "0xa0b8"\nbuy = "0x4580"\nsell_amount = "1"\nmax_price = "1"\nmax_fee_lamports = 1\n'
    with pytest.raises(ValueError, match="Solana"):
        load_config(_toml(tmp_path, evm, head='wallet = "0x5b38da6a701c568545dcfcb03fcb875f56beddc4"\n'))


# --- OKX の API ---


class FakeHttp:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    async def request(self, method, url, headers=None, body=None):
        self.calls.append((method, url, headers, body))
        status, reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return status, reply if isinstance(reply, str) else json.dumps(reply)


async def test_client_quote_and_swap_ask_for_what_we_mean():
    http = FakeHttp([(200, {"code": "0", "data": [{"ok": 1}]})])
    api = OkxDex(http, Credentials("k", "s", "p"), min_interval_sec=0, clock=lambda: NOW)
    await api.quote(501, USDC, WSOL, 10_000_000)
    await api.swap(501, USDC, WSOL, 10_000_000, "WalletX", "0.5")
    (m1, u1, _, _), (m2, u2, _, _) = http.calls
    q1, q2 = parse_qs(urlparse(u1).query), parse_qs(urlparse(u2).query)
    assert (m1, urlparse(u1).path) == ("GET", "/api/v6/dex/aggregator/quote")
    # ふつうの見積もり: Intent 注文の mode を付けない
    assert q1 == {"chainIndex": ["501"], "amount": ["10000000"], "swapMode": ["exactIn"], "fromTokenAddress": [USDC], "toTokenAddress": [WSOL]}
    assert (m2, urlparse(u2).path) == ("GET", "/api/v6/dex/aggregator/swap")
    assert q2 == {**q1, "slippagePercent": ["0.5"], "userWalletAddress": ["WalletX"]}
    # 手数料の行を自分では付けない
    assert not any("fee" in k.lower() or "tips" in k.lower() for k in q2)


# --- Solana の RPC ---


async def test_rpc_speaks_json_rpc_and_reads_the_replies():
    http = FakeHttp([
        (200, {"jsonrpc": "2.0", "id": 1, "result": {"context": {}, "value": {"blockhash": "Bh", "lastValidBlockHeight": 77}}}),
        (200, {"jsonrpc": "2.0", "id": 1, "result": {"context": {}, "value": [None]}}),
        (200, {"jsonrpc": "2.0", "id": 1, "result": 123}),
        (200, {"jsonrpc": "2.0", "id": 1, "result": {"context": {}, "value": None}}),
    ])
    rpc = SolanaRpc(http, "https://rpc.example/?api-key=SECRETKEY")
    assert await rpc.latest_blockhash() == ("Bh", 77)
    assert await rpc.signature_status("Sig") is None
    assert await rpc.block_height() == 123
    assert await rpc.fee_for_message("AAAA") is None
    bodies = [json.loads(c[3]) for c in http.calls]
    assert [b["method"] for b in bodies] == ["getLatestBlockhash", "getSignatureStatuses", "getBlockHeight", "getFeeForMessage"]
    # 古い取引も探させる (無いと、少し前に確定した取引を「見つからない」と返す RPC がある)
    assert bodies[1]["params"] == [["Sig"], {"searchTransactionHistory": True}]
    # 期限切れの判定は、確定済みの高さで
    assert bodies[2]["params"] == [{"commitment": "finalized"}]
    assert all(c[0] == "POST" and c[2]["Content-Type"] == "application/json" for c in http.calls)


async def test_rpc_errors_never_show_the_url_and_send_is_not_retried():
    url = "https://rpc.example/?api-key=SECRETKEY"
    http = FakeHttp([(200, {"jsonrpc": "2.0", "id": 1, "error": {"code": -32002, "message": "Transaction simulation failed"}})])
    with pytest.raises(RpcError) as ei:
        await SolanaRpc(http, url).send("AAAA")
    assert "simulation failed" in str(ei.value) and "SECRETKEY" not in str(ei.value) and "rpc.example" not in str(ei.value)
    # 公開の RPC は 429 を返す。送信は取り直さない (1 回だけ投げて、結果は署名で追う)
    http = FakeHttp([(429, "Too Many Requests")])
    with pytest.raises(RpcError) as ei:
        await SolanaRpc(http, url).send("AAAA")
    assert len(http.calls) == 1 and "SECRETKEY" not in str(ei.value)


async def test_rpc_reads_retry_on_429(monkeypatch):
    import tbf.http as h

    async def no_sleep(_):
        return None

    monkeypatch.setattr(h.asyncio, "sleep", no_sleep)
    http = FakeHttp([(429, "Too Many Requests"), (200, {"jsonrpc": "2.0", "id": 1, "result": 9})])
    assert await SolanaRpc(http, "https://x").block_height() == 9 and len(http.calls) == 2


# --- 取引を読む・確かめる・署名する ---


@pytest.mark.parametrize("kind", ["v0", "legacy"])
@pytest.mark.parametrize("encode", [b58encode, lambda raw: base64.b64encode(raw).decode()], ids=["base58", "base64"])
def test_tx_data_is_read_in_both_encodings(kind, encode):
    kp = Keypair()
    tx = make_tx(kp, kind)
    got = decode_tx(encode(bytes(tx)))
    assert bytes(got) == bytes(tx) and check_tx(got, str(kp.pubkey())) == []


def test_unreadable_tx_data_is_refused():
    for bad in ("", "0xdeadbeef", "not a transaction!", b58encode(b"\x01\x02\x03"), base64.b64encode(b"hello world").decode()):
        with pytest.raises(ValueError):
            decode_tx(bad)
    assert b58decode("11" + b58encode(b"\x05\x06")) == b"\x00\x00\x05\x06"


def test_only_single_signer_transactions_paid_by_us_are_signed():
    me, other = Keypair(), Keypair()
    assert check_tx(make_tx(me), str(me.pubkey())) == []
    # 払い手が別人
    assert check_tx(make_tx(other), str(me.pubkey()))
    # 自分のほかにも署名者が要る
    assert any("2 個" in p for p in check_tx(make_tx(me, extra_signer=other), str(me.pubkey())))
    assert check_tx(make_tx(me, "legacy", extra_signer=other), str(me.pubkey()))


@pytest.mark.parametrize("kind", ["v0", "legacy"])
def test_signing_changes_only_the_blockhash(kind):
    kp = Keypair()
    tx, fresh = make_tx(kp, kind), Hash.new_unique()
    signed = SolanaSigner(str(kp)).sign(tx, str(fresh))
    m0, m1 = tx.message, signed.message
    assert m1.recent_blockhash == fresh != m0.recent_blockhash
    assert (m1.header, m1.account_keys, m1.instructions) == (m0.header, m0.account_keys, m0.instructions)
    assert type(m1) is type(m0)
    assert signed.verify_with_results() == [True]


def test_signer_reads_both_key_formats_and_never_echoes_the_key():
    kp = Keypair()
    assert SolanaSigner(str(kp)).address == SolanaSigner(json.dumps(list(bytes(kp)))).address == str(kp.pubkey())
    assert str(kp) not in repr(SolanaSigner(str(kp)))
    broken = str(kp)[:-3]  # 読めない鍵。エラーの文に鍵の中身を出さない
    with pytest.raises(ValueError) as ei:
        SolanaSigner(broken)
    assert broken not in str(ei.value) and broken[:10] not in str(ei.value) and ei.value.__cause__ is None


def _look(e):
    from tbf.okxlimit.order import Look

    return Look(10_000_000, NEED + 1000, HIT, NEED, 6, 9, "USDC", "wSOL")


@pytest.mark.parametrize(
    "rr_over, tx_over, word",
    [
        ({}, {"minReceiveAmount": str(NEED - 1)}, "指値に届いていない"),
        ({}, {"minReceiveAmount": "0.5"}, "読めない"),  # 最小単位の整数でなければ信用しない
        ({}, {"minReceiveAmount": None}, "読めない"),
        ({}, {"from": "SomeoneElse"}, "送り主"),
        ({"fromTokenAmount": "20000000"}, {}, "売る量"),
        ({"toToken": {"decimal": "9", "tokenContractAddress": NATIVE_SOL}}, {}, "トークンが設定と違う"),
        ({"fromToken": {"decimal": "6"}}, {}, "トークンが設定と違う"),  # アドレスが返ってこなければ、確かめようがないので断る
        ({"toToken": {"decimal": "6", "tokenContractAddress": WSOL}}, {}, "桁数"),
        ({"priceImpactPercent": "-3.5"}, {}, "値段への影響が大きい"),
        ({"priceImpactPercent": "3.5"}, {}, "値段への影響が大きい"),  # 符号の向きが文書と違っても通さない
        ({"priceImpactPercent": ""}, {}, "読めない"),
        ({"toToken": {"decimal": "9", "tokenContractAddress": WSOL, "isHoneyPot": True}}, {}, "honeypot"),
    ],
)
def test_swap_reply_that_differs_from_the_request_is_refused(rr_over, tx_over, word):
    good, _ = check_swap(CFG, "Me", swap_reply("Me", "x"), _look(None))
    assert good == []
    bad, _ = check_swap(CFG, "Me", swap_reply("Me", "x", rr_over=rr_over, tx_over=tx_over), _look(None))
    assert any(word in b for b in bad), bad


def test_pinned_router_is_checked_when_configured():
    cfg = replace(CFG, settlement_contract="Router1111111111111111111111111111111111111")
    assert check_swap(cfg, "Me", swap_reply("Me", "x"), _look(None))[0] == []
    assert check_swap(cfg, "Me", swap_reply("Me", "x", tx_over={"to": "Other"}), _look(None))[0]


# --- 動き ---


async def test_waits_while_quote_is_below_limit(tmp_path):
    # 見積もりは指値ちょうどでも、余裕 (0.5%) を引くと届かない -> 何もしない
    e, api, rpc, logs, _ = setup(tmp_path, [NEED])
    await e.step()
    await e.step()
    assert e.state["state"] == WATCH and api.swap_calls == [] and rpc.calls == []
    assert "待ち" in logs[-1] and e.last_look is not None and not e.last_look.hit
    assert api.quote_calls[-1] == (501, USDC, WSOL, 10_000_000)


async def test_paper_records_the_hit_but_never_builds_or_sends(tmp_path):
    e, api, rpc, logs, _ = setup(tmp_path, [HIT, HIT, NEED, HIT], live=False)
    for _ in range(4):
        await e.step()
    # swap も RPC も呼ばない。届いた瞬間ごとに 1 行 (届いている間は増えない)
    assert api.swap_calls == [] and rpc.calls == [] and e.state["state"] == WATCH
    dry = e.store.history("sol", dry=True)
    assert [h["result"] for h in dry] == ["dry_run", "dry_run"] and e.store.history("sol") == []
    assert dry[0]["limit_price"] == 20 and dry[0]["signed_price"] < 20
    assert 'okxlimit_order_state{order="sol",mode="paper",state="watch"} 1' in metrics.render([e], False, 10)


@pytest.mark.parametrize("kind", ["v0", "legacy"])
@pytest.mark.parametrize("encode", [b58encode, lambda raw: base64.b64encode(raw).decode()], ids=["base58", "base64"])
async def test_live_hit_sends_once_and_fill_ends_it(tmp_path, kind, encode):
    e, api, rpc, logs, kp = setup(tmp_path, [HIT], kind=kind, encode=encode)
    wallet = str(kp.pubkey())
    rpc.statuses, rpc.tx_info = [None, {**OK, "confirmationStatus": "confirmed"}, OK], receipt(wallet)
    await e.step()
    # 見積もり -> swap -> blockhash -> 手数料 -> 試し実行 -> 送信 の順
    assert rpc.calls == ["blockhash", "fee", "simulate", "send"] and api.swap_calls == [(501, USDC, WSOL, 10_000_000, wallet, "0.5")]
    assert rpc.simulated == rpc.sent and len(rpc.sent) == 1
    sent = VersionedTransaction.from_bytes(base64.b64decode(rpc.sent[0]))
    # 送ったのは、自分 1 人が署名した取引。blockhash は RPC から取った新しいもの
    assert sent.verify_with_results() == [True] and str(sent.message.account_keys[0]) == wallet
    assert sent.message.recent_blockhash == rpc.blockhash
    sig = str(sent.signatures[0])
    st = e.state
    assert (st["state"], st["order_uid"], st["last_valid"], st["min_raw"]) == (SUBMITTED, sig, LAST_VALID, NEED + 1000)
    assert e.store.history("sol")[0]["result"] == "pending" and e.store.history("sol")[0]["uid"] == sig

    await e.step()  # まだ載っていない
    await e.step()  # 載ったが、確定 (finalized) はまだ
    assert e.state["state"] == SUBMITTED and len(rpc.sent) == 1 and "transaction" not in rpc.calls
    await e.step()  # 確定
    st = e.state
    assert st["state"] == FILLED_STATE and e.done
    # 受け取った量と売った量は、チェーンの残高の差から。手数料も残す
    assert (st["bought"], st["sold"], st["bought_source"], st["fee_lamports"]) == ("501234567", "10000000", "chain", 7000)
    h = e.store.history("sol")[0]
    assert (h["result"], h["bought"], h["fee_lamports"]) == ("filled", "501234567", 7000)
    # 約定したら二度と出さない (再起動しても)
    n = len(api.quote_calls)
    e2 = SolanaEngine(CFG, wallet, api, StateStore(tmp_path / "state.json"), e.signer, logs.append, lambda: NOW, rpc=rpc)
    await e2.step()
    assert len(rpc.sent) == 1 and len(api.quote_calls) == n and e2.done
    text = metrics.render([e], True, 10)
    assert 'okxlimit_order_state{order="sol",mode="live",state="filled"} 1' in text
    assert 'okxlimit_order_info{order="sol",mode="live",chain="501",sell="USDC",buy="wSOL"} 1' in text
    assert f'uid="{sig[:10]}",result="filled"' in text


async def test_fill_falls_back_to_min_receive_when_chain_cannot_be_read(tmp_path):
    for info in (None, RpcError("getTransaction: x"), {"meta": {"fee": 5000}}):
        e, api, rpc, logs, _ = setup(tmp_path / str(type(info).__name__), [HIT])
        rpc.statuses, rpc.tx_info = [OK], info
        await e.step()
        await e.step()
        st = e.state
        # 読めなくても約定は約定。控えめな値 (最低受取量) で、そうと分かるように記録する
        assert st["state"] == FILLED_STATE and (st["bought"], st["bought_source"]) == (str(NEED + 1000), "min_receive")
        assert st["sold"] == "10000000"


def test_fill_reads_native_sol_and_ignores_other_owners():
    w = "Me"
    # USDC を売ってネイティブの SOL を受け取る: lamports の差に手数料を足し戻す
    info = receipt(w, fee=7000)
    info["meta"]["postBalances"][0] = 50_000_000 + 400_000_000 - 7000
    f = read_fill(info, w, USDC, NATIVE_SOL)
    assert (f.bought_raw, f.sold_raw, f.fee_lamports) == (400_000_000, 10_000_000, 7000)
    # トークン: 自分の口座の差だけ (プールの wSOL は数えない)
    assert read_fill(receipt(w), w, USDC, WSOL).bought_raw == 501_234_567
    # 増えていない・meta が無い -> 読めない扱い (呼び出し側が最低受取量を使う)
    assert read_fill(receipt(w, wsol=(5, 5)), w, USDC, WSOL).bought_raw is None
    assert read_fill(None, w, USDC, WSOL) == read_fill({}, w, USDC, WSOL)


def _other_payer(kp, wallet):
    return swap_reply(wallet, b58encode(bytes(make_tx(Keypair()))))


def _two_signers(kp, wallet):
    return swap_reply(wallet, b58encode(bytes(make_tx(kp, extra_signer=Keypair()))))


@pytest.mark.parametrize(
    "swap, rpc_kw, word",
    [
        (lambda kp, w: swap_reply(w, b58encode(bytes(make_tx(kp))), min_raw=NEED - 1), {}, "指値に届いていない"),
        (lambda kp, w: swap_reply(w, b58encode(bytes(make_tx(kp))), rr_over={"priceImpactPercent": "-9"}), {}, "値段への影響"),
        (lambda kp, w: swap_reply(w, b58encode(bytes(make_tx(kp))), tx_over={"from": str(Keypair().pubkey())}), {}, "送り主"),
        (_other_payer, {}, "署名者"),
        (_two_signers, {}, "署名が 2 個"),
        (lambda kp, w: swap_reply(w, "!!!"), {}, "読めない"),
        (None, {"sim": {"err": {"InstructionError": [2, {"Custom": 6001}]}, "logs": ["Program log: slippage"]}}, "試し実行で失敗"),
        (None, {"fee": 9_000_000}, "手数料"),
        (None, {"fee": None}, "手数料"),
    ],
)
async def test_live_does_not_send_when_any_check_fails(tmp_path, swap, rpc_kw, word):
    e, api, rpc, logs, _ = setup(tmp_path, [HIT], rpc=FakeRpc(**rpc_kw), swap=swap)
    await e.step()
    await e.step()
    assert rpc.sent == [] and e.state["state"] == WATCH and e.store.history("sol") == []
    assert any(word in line for line in logs), logs
    # 中身がおかしい取引は、試し実行にも回さない (署名したものを外に出さない)
    if not rpc_kw:
        assert rpc.simulated == []


async def test_insufficient_balance_in_simulation_stops(tmp_path):
    for sim in (
        {"err": {"InstructionError": [2, {"Custom": 1}]}, "logs": ["Program log: Error: insufficient funds"]},
        {"err": "AccountNotFound", "logs": None},
        {"err": "InvalidAccountForFee", "logs": []},  # 空のウォレットで本物の RPC が返したもの
        {"err": {"InsufficientFundsForRent": {"account_index": 0}}, "logs": []},
    ):
        e, api, rpc, logs, _ = setup(tmp_path / str(len(str(sim))), [HIT], rpc=FakeRpc(sim=sim))
        await e.step()
        assert rpc.sent == [] and e.state["state"] == STOPPED_STATE and "残高" in e.state["reason"]
        await e.step()  # 止まったら、人が reset するまで見積もりも取らない
        assert len(api.quote_calls) == 1


async def test_unknown_send_result_blocks_until_the_transaction_is_dead(tmp_path):
    rpc = FakeRpc(send_error=TimeoutError("timed out"))
    e, api, rpc, logs, _ = setup(tmp_path, [HIT], rpc=rpc)
    with pytest.raises(TimeoutError):
        await e.step()
    st = e.state
    assert st["state"] == UNSURE and st["last_valid"] == LAST_VALID and e.store.history("sol")[0]["result"] == "unsure"
    rpc.send_error = None
    # 期限のブロックを過ぎても、余裕ぶんは待つ。その間は見積もりも swap も送信もしない
    for height in (LAST_VALID - 1, LAST_VALID + 1, LAST_VALID + DEAD_MARGIN_BLOCKS):
        rpc.height = height
        await e.step()
        assert e.state["state"] == UNSURE and len(rpc.sent) == 1 and len(api.swap_calls) == 1
    # 高さを先に聞いてから、状態を聞く (逆だと、その間に載った取引を見落とす)
    assert rpc.calls[-2:] == ["height", "status"]
    rpc.height = LAST_VALID + DEAD_MARGIN_BLOCKS + 1
    await e.step()
    # 確実に死んだ。見張りに戻り、同じ回でまた届いていれば出し直す
    assert e.store.history("sol")[0]["result"] == "expired"
    assert e.state["state"] == SUBMITTED and len(rpc.sent) == 2 and rpc.sent[0] != rpc.sent[1]


async def test_unknown_send_result_that_actually_landed_is_a_fill_not_a_second_buy(tmp_path):
    rpc = FakeRpc(send_error=RpcError("sendTransaction: HTTP 502"))
    e, api, rpc, logs, kp = setup(tmp_path, [HIT], rpc=rpc)
    with pytest.raises(RpcError):
        await e.step()
    rpc.send_error, rpc.statuses, rpc.tx_info = None, [OK], receipt(str(kp.pubkey()))
    rpc.height = LAST_VALID + 10_000  # 期限をとうに過ぎていても、載っていれば約定
    await e.step()
    assert e.state["state"] == FILLED_STATE and len(rpc.sent) == 1
    assert e.store.history("sol")[0]["result"] == "filled"


async def test_expired_transaction_goes_back_to_watching(tmp_path):
    e, api, rpc, logs, _ = setup(tmp_path, [HIT, NEED])
    await e.step()
    assert e.state["state"] == SUBMITTED
    rpc.height = LAST_VALID + DEAD_MARGIN_BLOCKS + 1
    await e.step()
    assert e.state["state"] == WATCH and e.store.history("sol")[0]["result"] == "expired"
    await e.step()  # もう届いていない -> 待つだけ
    assert len(rpc.sent) == 1 and "待ち" in logs[-1]


async def test_failed_transaction_retries_then_stops_after_repeated_failures(tmp_path):
    e, api, rpc, logs, kp = setup(tmp_path, [HIT])
    rpc.statuses, rpc.tx_info = [FAILED], receipt(str(kp.pubkey()), err=FAILED["err"])
    for n in range(1, MAX_CHAIN_FAILS + 1):
        await e.step()  # 送る
        assert e.state["state"] == SUBMITTED and len(rpc.sent) == n
        await e.step()  # 失敗が確定
        if n < MAX_CHAIN_FAILS:
            assert e.state == {"state": WATCH, "fails": n}
    # 失敗でも手数料はかかる。続いたら止める
    assert e.state["state"] == STOPPED_STATE and "失敗" in e.state["reason"]
    hist = e.store.history("sol")
    assert [h["result"] for h in hist] == ["failed"] * MAX_CHAIN_FAILS and all(h["fee_lamports"] == 7000 for h in hist)
    await e.step()
    assert len(rpc.sent) == MAX_CHAIN_FAILS


async def test_private_key_never_reaches_logs_state_or_metrics(tmp_path):
    e, api, rpc, logs, kp = setup(tmp_path, [HIT])
    rpc.statuses, rpc.tx_info = [OK], receipt(str(kp.pubkey()))
    await e.step()
    await e.step()
    secret, raw = str(kp), bytes(kp)
    seed58 = b58encode(raw[:32])
    out = "\n".join(logs) + (tmp_path / "state.json").read_text() + metrics.render([e], True, 10) + repr(e) + repr(e.signer)
    out += json.dumps(rpc.sent) + json.dumps(api.swap_calls)
    assert e.state["state"] == FILLED_STATE
    for needle in (secret, secret[:20], seed58, base64.b64encode(raw).decode(), base64.b64encode(raw[:32]).decode(), raw.hex(), raw[:32].hex()):
        assert needle not in out


# --- コマンド (鍵・ウォレット・cancel・reset) ---


def _cli_config(tmp_path, monkeypatch, mode="live", wallet=None):
    for k in ("OKXLIMIT_WALLET", "OKXLIMIT_SOLANA_WALLET", "OKXLIMIT_STATE_PATH", "OKXLIMIT_PRIVATE_KEY", "OKXLIMIT_SOLANA_PRIVATE_KEY", "ARB_RPC_SOLANA"):
        monkeypatch.delenv(k, raising=False)
    for k in ("OKX_API_KEY", "OKX_SECRET_KEY", "OKX_PASSPHRASE"):
        monkeypatch.setenv(k, "x")
    head = f'solana_wallet = "{wallet}"\n' if wallet else ""
    return _toml(tmp_path, SOL_ORDER + f'mode = "{mode}"\n', head=head)


async def test_live_solana_order_without_key_waits_instead_of_running_as_paper(tmp_path, monkeypatch):
    import tbf.okxlimit.__main__ as m

    seen = {}

    async def fake_wait(port, cfg, missing, stop=None):
        seen["missing"] = missing
        return 0

    monkeypatch.setattr(m, "_wait_unconfigured", fake_wait)
    p = _cli_config(tmp_path, monkeypatch)
    assert await m.main(["run", "--config", str(p), "--metrics-port", "18790"]) == 0
    # EVM の鍵は求めない (EVM の live は無い)。Solana の鍵とウォレットの両方が要る
    assert seen["missing"] == ["OKXLIMIT_SOLANA_PRIVATE_KEY", "OKXLIMIT_SOLANA_WALLET"]
    # 常駐でないとき (metrics 無し) は、鍵が無ければ始めずに止まる
    with pytest.raises(SystemExit, match="OKXLIMIT_SOLANA_PRIVATE_KEY"):
        await m.main(["run", "--config", str(p)])
    # paper だけなら Solana の鍵は要らない
    seen.clear()
    monkeypatch.delenv("OKX_API_KEY")
    p = _cli_config(tmp_path, monkeypatch, mode="paper")
    monkeypatch.delenv("OKX_API_KEY")
    assert await m.main(["run", "--config", str(p), "--metrics-port", "18790"]) == 0
    assert seen["missing"] == ["OKX_API_KEY"]


def test_key_that_does_not_match_the_wallet_is_refused(tmp_path, monkeypatch):
    import tbf.okxlimit.__main__ as m

    kp, other = Keypair(), Keypair()
    cfg = load_config(_cli_config(tmp_path, monkeypatch, wallet=str(other.pubkey())))
    monkeypatch.setenv("OKXLIMIT_SOLANA_PRIVATE_KEY", str(kp))
    with pytest.raises(SystemExit) as ei:
        m._solana_signer(cfg)
    assert "違う" in str(ei.value) and str(kp) not in str(ei.value)
    monkeypatch.setenv("OKXLIMIT_SOLANA_PRIVATE_KEY", "abc")
    with pytest.raises(SystemExit, match="読めない"):
        m._solana_signer(cfg)
    cfg = load_config(_cli_config(tmp_path, monkeypatch, wallet=str(kp.pubkey())))
    monkeypatch.setenv("OKXLIMIT_SOLANA_PRIVATE_KEY", str(kp))
    assert m._solana_signer(cfg).address == str(kp.pubkey())


def test_only_live_solana_orders_get_the_solana_signer(tmp_path, monkeypatch):
    import tbf.okxlimit.__main__ as m

    kp = Keypair()
    cfg = load_config(_cli_config(tmp_path, monkeypatch, mode="paper", wallet=str(kp.pubkey())))
    evm_signer, sol_signer = object(), SolanaSigner(str(kp))
    (e,) = m._engines(cfg, None, StateStore(tmp_path / "s.json"), evm_signer, sol_signer, None)
    assert isinstance(e, SolanaEngine) and e.signer is None  # paper には鍵を渡さない
    cfg = load_config(_cli_config(tmp_path, monkeypatch, mode="live", wallet=str(kp.pubkey())))
    (e,) = m._engines(cfg, None, StateStore(tmp_path / "s.json"), evm_signer, sol_signer, None)
    # EVM の署名器は Solana の指値に渡らない
    assert e.signer is sol_signer and e.wallet == str(kp.pubkey())


async def test_cancel_explains_and_reset_refuses_while_result_is_unknown(tmp_path, monkeypatch):
    import tbf.okxlimit.__main__ as m

    p = _cli_config(tmp_path, monkeypatch, mode="paper")
    with pytest.raises(SystemExit, match="Solana の指値に cancel は無い"):
        await m.main(["cancel", "--config", str(p), "--order", "s"])
    store = StateStore(tmp_path / "s.json")
    store.put("s", state=UNSURE, order_uid="Sig", last_valid=5, sell_raw=1, min_raw=1, fails=0)
    with pytest.raises(SystemExit, match="結果がまだ分からない"):
        await m.main(["reset", "--config", str(p), "--order", "s"])
    store.put("s", state=STOPPED_STATE, reason="x")
    assert await m.main(["reset", "--config", str(p), "--order", "s"]) == 0
    assert StateStore(tmp_path / "s.json").get("s")["state"] == WATCH
