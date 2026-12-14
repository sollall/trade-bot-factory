"""OKX DEX の指値 (tbf/okxlimit)。API は偽物に差し替える"""

import base64
import hashlib
import hmac
import json
from decimal import Decimal

import pytest

from tbf.okxlimit.client import Credentials, OkxDex, OkxError, iso_timestamp, sign_request
from tbf.okxlimit.order import (
    FILLED_STATE,
    STOPPED_STATE,
    SUBMITTED,
    UNSURE,
    WATCH,
    Engine,
    OrderConfig,
    StateStore,
    check_before_signing,
    load_config,
    read_quote,
    to_raw,
)

WALLET = "0x5b38da6a701c568545dcfcb03fcb875f56beddc4"
USDC, PAXG = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48", "0x45804880de22913dafe09f4980848ece6ecbaf78"
CFG = OrderConfig(name="buy", chain=1, sell=USDC, buy=PAXG, sell_amount=Decimal("100"), max_price=Decimal("3500"), sell_decimals=6)
NOW = 1_800_000_000.0


def quote(min_paxg: str, now: float = NOW, **msg_over) -> dict:
    """USDC 100 枚 -> PAXG の見積もり。min_paxg が署名する最低受取量"""
    raw_min = to_raw(Decimal(min_paxg), 18)
    msg = {
        "appData": "0x" + "ab" * 32,
        "commissionInfos": [],
        "fromTokenAddress": USDC,
        "toTokenAddress": PAXG,
        "owner": "0x5B38Da6a701c568545dCfcB03FcB875f56beddC4",
        "receiver": "0x5B38Da6a701c568545dCfcB03FcB875f56beddC4",
        "fromTokenAmount": "100000000",
        "toTokenAmount": str(raw_min),
        "validTo": int(now) + 180,
        "partiallyFillable": False,
        **msg_over,
    }
    return {
        "quoteId": "777",
        "fromToken": {"decimal": "6", "tokenSymbol": "USDC", "isHoneyPot": False},
        "toToken": {"decimal": "18", "tokenSymbol": "PAXG", "isHoneyPot": False},
        "toTokenAmount": str(int(raw_min * 1.005)),
        "signData": {
            "primaryType": "Order",
            "domain": {"name": "OKX Intent Swap", "version": "v1.0.0", "chainId": 1, "verifyingContract": "0x" + "11" * 20},
            "types": {},
            "message": msg,
        },
    }


class FakeApi:
    def __init__(self, quotes, statuses=(), create_error=None):
        self.quotes, self.statuses, self.create_error = list(quotes), list(statuses), create_error
        self.created, self.quote_calls = [], []

    async def intent_quote(self, chain, sell, buy, sell_raw, wallet, slippage, expiration):
        self.quote_calls.append(sell_raw)
        return self.quotes.pop(0) if len(self.quotes) > 1 else self.quotes[0]

    async def create_order(self, chain, q, signature):
        if self.create_error:
            raise self.create_error
        self.created.append((q, signature))
        return f"0xuid{len(self.created)}"

    async def order_status(self, uid):
        return {"status": self.statuses.pop(0), "fromTokenAmount": "100", "toTokenAmount": "0.029"}


class FakeSigner:
    address = WALLET

    def __init__(self):
        self.signed = []

    def sign_typed_data(self, sign_data):
        self.signed.append(sign_data)
        return "0xsig"


def engine(tmp_path, api, signer=None, cfg=CFG, now=NOW):
    logs = []
    clock = {"t": now}
    e = Engine(cfg, WALLET, api, StateStore(tmp_path / "state.json"), signer, logs.append, lambda: clock["t"])
    return e, logs, clock


# --- 設定と指値の換算 ---


def test_limit_to_min_receive():
    assert CFG.min_receive_amount() == Decimal("100") / Decimal("3500")
    sell = OrderConfig(name="s", chain=1, sell=PAXG, buy=USDC, sell_amount=Decimal("2"), min_price=Decimal("3700"))
    assert sell.min_receive_amount() == Decimal("7400")
    direct = OrderConfig(name="d", chain=1, sell=USDC, buy=PAXG, sell_amount=Decimal("100"), min_receive=Decimal("0.03"))
    assert direct.min_receive_amount() == Decimal("0.03")


@pytest.mark.parametrize(
    "over",
    [
        {"max_price": None},  # 指値が無い
        {"min_price": Decimal("1")},  # 指値が 2 つ
        {"sell_amount": Decimal("0")},
        {"expiration_sec": 301},
        {"buy": USDC},
    ],
)
def test_bad_config_is_rejected(over):
    from dataclasses import replace

    with pytest.raises(ValueError):
        replace(CFG, **over).validate()


def test_need_is_rounded_up():
    # 100 / 3500 = 0.0285714... は割り切れない。切り捨てると指値より 1 最小単位だけ悪い約定を通してしまう
    look = read_quote(CFG, quote("0.03"), 100_000_000)
    assert look.need_raw * 3500 >= 100 * 10**18
    assert (look.need_raw - 1) * 3500 < 100 * 10**18


def test_example_config_loads():
    cfg = load_config("okxlimit.toml")
    assert cfg.orders[0].name == "buy-paxg" and cfg.orders[0].sell_decimals == 6


# --- API の署名 ---


def test_request_signature_matches_spec():
    ts = iso_timestamp(1_607_418_537.715)
    assert ts == "2020-12-08T09:08:57.715Z"
    path = "/api/v6/dex/aggregator/quote?chainIndex=1"
    want = base64.b64encode(hmac.new(b"secret", (ts + "GET" + path).encode(), hashlib.sha256).digest()).decode()
    assert sign_request("secret", ts, "GET", path) == want
    assert sign_request("secret", ts, "POST", path, '{"a":1}') != want


class FakeHttp:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    async def request(self, method, url, headers=None, body=None):
        self.calls.append((method, url, headers, body))
        return 200, json.dumps(self.reply)


async def test_client_signs_exactly_what_it_sends():
    http = FakeHttp({"code": "0", "data": [{"orderUid": "0xabc"}]})
    api = OkxDex(http, Credentials("k", "s", "p"), min_interval_sec=0, clock=lambda: NOW)
    assert await api.create_order(1, quote("0.03"), "0xsig") == "0xabc"
    method, url, headers, body = http.calls[0]
    path = url.removeprefix("https://web3.okx.com")
    assert method == "POST" and path == "/api/v6/dex/aggregator/intent/create-order"
    assert headers["OK-ACCESS-SIGN"] == sign_request("s", headers["OK-ACCESS-TIMESTAMP"], "POST", path, body)
    sent = json.loads(body)
    assert sent["toTokenAmount"] == str(to_raw(Decimal("0.03"), 18)) and sent["quoteId"] == "777" and sent["signature"] == "0xsig"


async def test_client_raises_on_error_code():
    api = OkxDex(FakeHttp({"code": "50103", "msg": "no key"}), Credentials("k", "s", "p"), min_interval_sec=0, clock=lambda: NOW)
    with pytest.raises(OkxError):
        await api.order_status("0x1")


# --- 署名の前の確認 ---


def problems(q, cfg=CFG, now=NOW):
    return check_before_signing(cfg, WALLET, q, read_quote(cfg, q, 100_000_000), now)


def test_good_quote_passes():
    assert problems(quote("0.03")) == []


@pytest.mark.parametrize(
    "msg_over",
    [
        {"owner": "0x" + "22" * 20},
        {"receiver": "0x" + "22" * 20},  # 受取先が他人
        {"fromTokenAmount": "200000000"},  # 売る量が倍
        {"toTokenAddress": USDC},
        {"validTo": int(NOW) + 86_400},  # 期限が長すぎる
        {"validTo": int(NOW) - 1},
        {"commissionInfos": [{"feePercent": "30000000", "referrerWalletAddress": "0x" + "33" * 20, "flag": "0"}]},
    ],
)
def test_tampered_message_is_refused(msg_over):
    assert problems(quote("0.03", **msg_over)) != []


def test_below_limit_is_refused():
    assert problems(quote("0.028")) != []


def test_wrong_chain_contract_and_honeypot_are_refused():
    q = quote("0.03")
    q["signData"]["domain"]["chainId"] = 56
    assert problems(q) != []
    from dataclasses import replace

    assert problems(quote("0.03"), cfg=replace(CFG, settlement_contract="0x" + "99" * 20)) != []
    assert problems(quote("0.03"), cfg=replace(CFG, settlement_contract="0x" + "11" * 20)) == []
    q = quote("0.03")
    q["toToken"]["isHoneyPot"] = True
    assert problems(q) != []


def test_commission_allowed_only_when_opted_in():
    from dataclasses import replace

    q = quote("0.03", commissionInfos=[{"feePercent": "1", "referrerWalletAddress": "0x" + "33" * 20, "flag": "0"}])
    assert problems(q, cfg=replace(CFG, allow_commission=True)) == []


# --- 注文の流れ ---


async def test_waits_while_price_is_worse_than_limit(tmp_path):
    api, signer = FakeApi([quote("0.028")]), FakeSigner()
    e, logs, _ = engine(tmp_path, api, signer)
    await e.step()
    assert api.created == [] and signer.signed == [] and e.state["state"] == WATCH
    assert api.quote_calls == [100_000_000]  # sell_decimals を書いてあれば、桁数を聞く見積もりは引かない


async def test_dry_run_never_signs_or_orders(tmp_path):
    api = FakeApi([quote("0.03")])
    e, logs, _ = engine(tmp_path, api, signer=None)
    await e.step()
    assert api.created == [] and e.state["state"] == WATCH and "ドライラン" in logs[-1]


async def test_hit_submits_then_fill_ends_it(tmp_path):
    api, signer = FakeApi([quote("0.03")], statuses=[5, 1]), FakeSigner()
    e, logs, _ = engine(tmp_path, api, signer)
    await e.step()
    assert len(api.created) == 1 and e.state["state"] == SUBMITTED and e.state["order_uid"] == "0xuid1"
    assert signer.signed[0] is api.created[0][0]["signData"]  # 確かめた見積もりそのものに署名している
    await e.step()  # オークション中
    assert e.state["state"] == SUBMITTED
    await e.step()  # 約定
    assert e.state["state"] == FILLED_STATE and e.done
    await e.step()
    await e.step()
    assert len(api.created) == 1  # 約定した指値は二度と出さない


async def test_filled_survives_restart(tmp_path):
    api = FakeApi([quote("0.03")], statuses=[1])
    e, _, _ = engine(tmp_path, api, FakeSigner())
    await e.step()
    await e.step()
    e2, _, _ = engine(tmp_path, FakeApi([quote("0.03")]), FakeSigner())
    await e2.step()
    assert e2.done and e2.api.created == []


async def test_expired_goes_back_to_watching_and_can_resubmit(tmp_path):
    api = FakeApi([quote("0.03")], statuses=[-7])
    e, _, _ = engine(tmp_path, api, FakeSigner())
    await e.step()
    await e.step()
    assert e.state["state"] == WATCH
    await e.step()
    assert len(api.created) == 2


@pytest.mark.parametrize("status", [-6, -2])
async def test_insufficient_or_cancelled_stops(tmp_path, status):
    api = FakeApi([quote("0.03")], statuses=[status])
    e, _, _ = engine(tmp_path, api, FakeSigner())
    await e.step()
    await e.step()
    assert e.state["state"] == STOPPED_STATE and e.done
    await e.step()
    assert len(api.created) == 1


async def test_rejected_order_returns_to_watch(tmp_path):
    api = FakeApi([quote("0.03")], create_error=OkxError("51000", "bad"))
    e, logs, _ = engine(tmp_path, api, FakeSigner())
    await e.step()
    assert e.state["state"] == WATCH and "断られた" in logs[-1]


async def test_network_error_after_signing_blocks_until_expiry(tmp_path):
    # 署名して投げたが返事が来ない = 注文が出たかどうか分からない。期限が切れるまで次を出さない (二重に買わない)
    api = FakeApi([quote("0.03")], create_error=OSError("timeout"))
    e, _, clock = engine(tmp_path, api, FakeSigner())
    with pytest.raises(OSError):
        await e.step()
    assert e.state["state"] == UNSURE
    api.create_error = None
    clock["t"] = NOW + 100
    await e.step()
    assert api.created == [] and e.state["state"] == UNSURE
    clock["t"] = NOW + 180 + 31
    api.quotes = [quote("0.03", now=clock["t"])]
    await e.step()
    assert len(api.created) == 1 and e.state["state"] == SUBMITTED


# --- 置きっぱなし (resting) ---

from dataclasses import replace as _replace  # noqa: E402

REST = _replace(CFG, resting=True)


async def test_resting_submits_at_limit_before_quote_reaches_it(tmp_path):
    api, signer = FakeApi([quote("0.028")], statuses=[5, -7, 1]), FakeSigner()
    e, logs, clock = engine(tmp_path, api, signer, cfg=REST)
    await e.step()
    need = to_raw(Decimal(100) / Decimal(3500), 18, round_up=True)
    q, _ = api.created[0]
    assert q["signData"]["message"]["toTokenAmount"] == str(need)  # 最低受取量は指値ちょうど (それより悪くは約定しない)
    assert signer.signed[0] is q["signData"] and q["quoteId"] == "777"  # 出した中身そのものに署名している
    assert api.quotes[0]["signData"]["message"]["toTokenAmount"] != str(need)  # 元の見積もりは書き換えない
    assert e.state["state"] == SUBMITTED and "置きっぱなし" in logs[-1]
    assert e.last_look.signed_min_raw == to_raw(Decimal("0.028"), 18)  # Grafana には相場の方を出す
    assert e.store.history("buy")[0]["signed_price"] == pytest.approx(3500)
    await e.step()  # オークション中
    assert len(api.created) == 1
    clock["t"] = NOW + 200
    api.quotes = [quote("0.028", now=clock["t"])]
    await e.step()  # 期限切れ -> 次の回を待たずに出し直す
    assert len(api.created) == 2 and e.state["state"] == SUBMITTED
    await e.step()  # 約定
    assert e.done and len(api.created) == 2


async def test_resting_uses_the_quote_as_is_when_it_already_hits(tmp_path):
    api = FakeApi([quote("0.03")])
    e, _, _ = engine(tmp_path, api, FakeSigner(), cfg=REST)
    await e.step()
    assert api.created[0][0] is api.quotes[0]


async def test_resting_rejection_backs_off_to_plain_watching(tmp_path):
    from tbf.okxlimit.order import REST_BACKOFF_SEC

    api = FakeApi([quote("0.028")], create_error=OkxError("51000", "bad"))
    e, logs, clock = engine(tmp_path, api, FakeSigner(), cfg=REST)
    await e.step()
    assert e.state["state"] == WATCH and "置きっぱなしの注文を断られた" in logs[-1]
    api.create_error = None
    clock["t"] = NOW + 10
    await e.step()
    assert api.created == [] and "待ち" in logs[-1]  # 断られた直後は置きっぱなしを試さない
    api.quotes = [quote("0.03", now=clock["t"])]
    await e.step()
    assert len(api.created) == 1  # その間も、見積もりが届けばふつうに出す


async def test_resting_dry_run_and_default_off(tmp_path):
    api = FakeApi([quote("0.028")])
    e, logs, _ = engine(tmp_path, api, signer=None, cfg=REST)
    await e.step()
    assert api.created == [] and e.state["state"] == WATCH and "ドライラン" in logs[-1]
    assert CFG.resting is False


# --- 出した注文の履歴 (Grafana の表に出す) ---


async def test_history_records_each_submission_and_its_result(tmp_path):
    api = FakeApi([quote("0.03")], statuses=[5, -7, 1])
    e, _, clock = engine(tmp_path, api, FakeSigner())
    await e.step()  # 1 回目を出す
    (h,) = e.store.history("buy")
    assert h["seq"] == 1 and h["uid"] == "0xuid1" and h["result"] == "pending" and h["at"] == NOW
    assert h["limit_price"] == 3500 and h["signed_price"] == pytest.approx(100 / 0.03)  # 指値と、出したときの値段
    await e.step()  # オークション中: まだ結果待ち
    assert e.store.history("buy")[0]["result"] == "pending"
    clock["t"] = NOW + 200
    await e.step()  # 期限切れ
    assert e.store.history("buy")[0]["result"] == "expired" and e.store.history("buy")[0]["closed_at"] == NOW + 200
    api.quotes = [quote("0.03", now=clock["t"])]
    await e.step()  # 出し直す
    await e.step()  # 約定
    assert [(h["seq"], h["uid"], h["result"]) for h in e.store.history("buy")] == [(1, "0xuid1", "expired"), (2, "0xuid2", "filled")]
    assert e.store.submissions_total("buy") == 2

    # 再起動しても履歴は残り、状態の読み書きを邪魔しない。reset しても消えない
    store = StateStore(tmp_path / "state.json")
    assert len(store.history("buy")) == 2 and store.get("buy")["state"] == FILLED_STATE
    store.put("buy", state=WATCH)
    assert len(StateStore(tmp_path / "state.json").history("buy")) == 2


async def test_history_skips_rejections_marks_unsure_and_is_capped(tmp_path):
    api = FakeApi([quote("0.03")], create_error=OkxError("51000", "bad"))
    e, _, _ = engine(tmp_path, api, FakeSigner())
    await e.step()
    assert e.store.history("buy") == []  # 断られた = 出ていない。履歴を埋めない

    api.create_error = OSError("timeout")
    with pytest.raises(OSError):
        await e.step()
    (h,) = e.store.history("buy")
    assert h["result"] == "unsure" and h["uid"] == ""

    from tbf.okxlimit.order import HISTORY_KEEP

    for i in range(HISTORY_KEEP + 5):
        e.store.record("buy", uid=f"0x{i}", result="expired", at=NOW + i)
    items = e.store.history("buy")
    assert len(items) == HISTORY_KEEP and items[-1]["seq"] == e.store.submissions_total("buy") == HISTORY_KEEP + 6


async def test_dry_run_records_once_per_hit_apart_from_real_history(tmp_path):
    from tbf.okxlimit import metrics

    api = FakeApi([quote("0.03")])
    e, _, clock = engine(tmp_path, api, signer=None)
    await e.step()
    await e.step()  # 届いたまま: 増やさない
    (h,) = e.store.history("buy", dry=True)
    assert h["seq"] == 1 and h["result"] == "dry_run" and h["at"] == NOW and h["limit_price"] == 3500
    assert api.created == [] and e.store.history("buy") == [] and e.store.submissions_total("buy") == 0

    api.quotes = [quote("0.028")]
    await e.step()  # 離れた
    clock["t"] = NOW + 60
    api.quotes = [quote("0.03", now=clock["t"])]
    await e.step()  # また届いた: 1 行増える
    assert [h["seq"] for h in e.store.history("buy", dry=True)] == [1, 2]

    text = metrics.render([e], send=False, poll_interval_sec=10)
    assert _sub(text, seq="d2", result="dry_run") == NOW + 60
    assert _value(text, "okxlimit_order_submissions_total", order="buy") == 0
    # 再起動しても残る
    assert len(StateStore(tmp_path / "state.json").history("buy", dry=True)) == 2


async def test_dry_run_does_not_record_what_would_be_refused(tmp_path):
    api = FakeApi([quote("0.03", commissionInfos=[{"feePercent": "1", "referrerWalletAddress": "0x" + "33" * 20, "flag": "0"}])])
    e, _, _ = engine(tmp_path, api, signer=None)
    await e.step()
    assert e.store.history("buy", dry=True) == []


def test_price_direction_follows_how_the_limit_is_written():
    from tbf.okxlimit.order import prices

    buy = prices(CFG, read_quote(CFG, quote("0.028"), 100_000_000))
    assert buy.limit == pytest.approx(Decimal(3500)) and buy.signed == pytest.approx(Decimal(100) / Decimal("0.028"))
    assert buy.signed > buy.limit  # 買い: 指値より高い = まだ届いていない
    sell_cfg = OrderConfig(name="s", chain=1, sell=USDC, buy=PAXG, sell_amount=Decimal("100"), min_price=Decimal("0.0003"), sell_decimals=6)
    sell = prices(sell_cfg, read_quote(sell_cfg, quote("0.028"), 100_000_000))
    assert sell.limit == pytest.approx(Decimal("0.0003")) and sell.signed == pytest.approx(Decimal("0.00028"))


def test_order_name_cannot_collide_with_history_key():
    with pytest.raises(ValueError):
        OrderConfig(name="_history", chain=1, sell=USDC, buy=PAXG, sell_amount=Decimal("1"), max_price=Decimal("1")).validate()


def _sub(text: str, **labels) -> float:
    """okxlimit_submission_timestamp_seconds のうち、ラベルが全部合う 1 行の値"""
    rows = [ln for ln in text.splitlines() if ln.startswith("okxlimit_submission_timestamp_seconds{") and all(f'{k}="{v}"' in ln for k, v in labels.items())]
    assert len(rows) == 1, rows
    return float(rows[0].split()[-1])


async def test_metrics_show_prices_and_submission_history(tmp_path):
    from tbf.okxlimit import metrics

    api = FakeApi([quote("0.03")], statuses=[-7, 1])
    e, _, clock = engine(tmp_path, api, FakeSigner())
    await e.step()
    text = metrics.render([e], send=True, poll_interval_sec=10)
    assert _value(text, "okxlimit_order_limit_price", order="buy") == 3500
    assert _value(text, "okxlimit_order_signed_price", order="buy") == pytest.approx(100 / 0.03)
    assert _value(text, "okxlimit_order_quoted_price", order="buy") == pytest.approx(100 / 0.03 / 1.005)
    assert _sub(text, seq="1", result="pending", limit_price="3500") == NOW
    await e.step()  # 期限切れ
    clock["t"] = NOW + 300
    api.quotes = [quote("0.03", now=clock["t"])]
    await e.step()  # 出し直す
    await e.step()  # 約定
    text = metrics.render([e], send=True, poll_interval_sec=10)
    assert _value(text, "okxlimit_order_submissions_total", order="buy") == 2
    assert _sub(text, seq="1", result="expired") == NOW
    assert _sub(text, seq="2", result="filled", uid="0xuid2") == NOW + 300
    assert 'result="pending"' not in text  # 結果が出たら、結果待ちの行は残らない
    assert WALLET not in text

    # orderUid は頭の 10 文字だけ出す (全体にウォレットのアドレスが入っていても漏らさない)
    e.store.record("buy", uid="0x" + "cd" * 32 + WALLET[2:], result="pending", at=NOW)
    text = metrics.render([e], send=True, poll_interval_sec=10)
    assert 'uid="0xcdcdcdcd"' in text and WALLET[2:] not in text


async def test_decimals_are_probed_when_not_configured_and_mismatch_stops(tmp_path):
    from dataclasses import replace

    api = FakeApi([quote("0.028")])
    e, _, _ = engine(tmp_path, api, FakeSigner(), cfg=replace(CFG, sell_decimals=None))
    await e.step()
    assert api.quote_calls == [10**6, 100_000_000]
    e2, _, _ = engine(tmp_path, FakeApi([quote("0.03")]), FakeSigner(), cfg=replace(CFG, sell_decimals=18))
    with pytest.raises(ValueError):
        await e2.step()
    assert e2.api.created == []


def test_real_eip712_signature_recovers_to_signer():
    pytest.importorskip("eth_account")
    from eth_account import Account
    from eth_account.messages import encode_typed_data

    from tbf.okxlimit.signer import EthAccountSigner

    signer = EthAccountSigner("0x" + "01" * 32)  # テスト専用の鍵
    sd = quote("0.03")["signData"]
    sd["message"].update(swapMode="0x" + "00" * 32, owner=signer.address, receiver=signer.address)
    sd["types"] = {
        "EIP712Domain": [
            {"name": "name", "type": "string"},
            {"name": "version", "type": "string"},
            {"name": "chainId", "type": "uint256"},
            {"name": "verifyingContract", "type": "address"},
        ],
        "Order": [
            {"name": "fromTokenAddress", "type": "address"},
            {"name": "toTokenAddress", "type": "address"},
            {"name": "owner", "type": "address"},
            {"name": "receiver", "type": "address"},
            {"name": "fromTokenAmount", "type": "uint256"},
            {"name": "toTokenAmount", "type": "uint256"},
            {"name": "validTo", "type": "uint32"},
            {"name": "appData", "type": "bytes32"},
            {"name": "swapMode", "type": "bytes32"},
            {"name": "partiallyFillable", "type": "bool"},
            {"name": "commissionInfos", "type": "CommissionInfo[]"},
        ],
        "CommissionInfo": [
            {"name": "feePercent", "type": "uint256"},
            {"name": "referrerWalletAddress", "type": "address"},
            {"name": "flag", "type": "uint256"},
        ],
    }
    sig = signer.sign_typed_data(sd)
    assert sig.startswith("0x") and len(sig) == 132
    assert Account.recover_message(encode_typed_data(full_message=sd), signature=sig) == signer.address


# --- Grafana 用の数字 (tbf/okxlimit/metrics.py) ---


def _value(text: str, name: str, **labels) -> float:
    """その名前で、渡したラベルを全部持つ行の値 (mode など、ほかのラベルが付いていてもよい)"""
    want = [f'{k}="{v}"' for k, v in labels.items()]
    for line in text.splitlines():
        head = line.split(" ")[0]
        if (head == name or head.startswith(name + "{")) and all(w in head for w in want):
            return float(line.split()[-1])
    raise KeyError((name, labels))


async def test_metrics_show_state_gap_and_errors(tmp_path):
    from tbf.okxlimit import metrics

    e, _, _ = engine(tmp_path, FakeApi([quote("0.028")]))
    text = metrics.render([e], send=False, poll_interval_sec=10)
    assert _value(text, "okxlimit_order_state", order="buy", state="watch") == 1
    assert _value(text, "okxlimit_order_state", order="buy", state="filled") == 0
    assert "okxlimit_order_gap_percent{" not in text  # 見積もりを取る前は出さない
    assert _value(text, "okxlimit_send_enabled") == 0

    await e.step()
    e.errors += 2
    text = metrics.render([e], send=True, poll_interval_sec=10)
    need = 100 / 3500
    assert _value(text, "okxlimit_order_limit_receive", order="buy") == pytest.approx(need)
    assert _value(text, "okxlimit_order_signed_min_receive", order="buy") == pytest.approx(0.028)
    assert _value(text, "okxlimit_order_gap_percent", order="buy") == pytest.approx((0.028 / need - 1) * 100, abs=1e-4)
    assert _value(text, "okxlimit_order_last_quote_timestamp_seconds", order="buy") == NOW
    assert _value(text, "okxlimit_order_errors_total", order="buy") == 2
    assert _value(text, "okxlimit_send_enabled") == 1
    assert "0xsig" not in text and WALLET not in text  # 署名やウォレットは出さない


async def test_metrics_server_answers_only_metrics():
    import asyncio

    from tbf.okxlimit import metrics

    server = await metrics.serve(0, lambda: "okxlimit_up 1\n")
    port = server.sockets[0].getsockname()[1]

    async def get(path):
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(f"GET {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        await w.drain()
        data = await r.read()
        w.close()
        return data.decode()

    try:
        ok = await get("/metrics")
        assert ok.startswith("HTTP/1.1 200") and ok.endswith("okxlimit_up 1\n")
        assert (await get("/")).startswith("HTTP/1.1 404")
    finally:
        server.close()
        await server.wait_closed()


# --- サーバーの常駐 (deploy/services/okxlimit.service): 鍵が無くても落ちずに「鍵待ち」を出す ---


def test_metrics_say_when_keys_are_missing():
    from tbf.okxlimit import metrics

    assert _value(metrics.render([], send=False, poll_interval_sec=10), "okxlimit_configured") == 1
    text = metrics.render([], send=False, poll_interval_sec=10, configured=False)
    assert _value(text, "okxlimit_configured") == 0
    assert _value(text, "okxlimit_up") == 1


async def test_run_without_keys_waits_and_serves_metrics(tmp_path, monkeypatch):
    import asyncio
    import socket

    from tbf.okxlimit import __main__ as cli
    from tbf.okxlimit.order import load_config

    for k in ("OKX_API_KEY", "OKX_SECRET_KEY", "OKX_PASSPHRASE", "OKXLIMIT_WALLET", "OKXLIMIT_STATE_PATH"):
        monkeypatch.delenv(k, raising=False)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    stop = asyncio.Event()
    task = asyncio.create_task(cli._wait_unconfigured(port, load_config("okxlimit.toml"), cli._missing_keys(), stop))
    await asyncio.sleep(0.1)
    assert not task.done()  # 落ちずに待っている
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(b"GET /metrics HTTP/1.1\r\nHost: x\r\n\r\n")
    await w.drain()
    body = (await r.read()).decode()
    w.close()
    assert "okxlimit_configured 0" in body
    stop.set()
    assert await asyncio.wait_for(task, timeout=5) == 0


async def test_config_command_needs_no_keys(monkeypatch, capsys):
    from tbf.okxlimit import __main__ as cli

    for k in ("OKX_API_KEY", "OKX_SECRET_KEY", "OKX_PASSPHRASE", "OKXLIMIT_WALLET"):
        monkeypatch.delenv(k, raising=False)
    assert await cli.main(["config", "--config", "okxlimit.toml"]) == 0
    assert "buy-paxg" in capsys.readouterr().out


# ---- Agentic Wallet の指値 (venue = "agentic")。onchainos は偽物に差し替える ----

from tbf.okxlimit import agentic  # noqa: E402
from tbf.okxlimit.agentic import AgenticEngine, OnchainosError, OnchainosUnclear, create_limit_args  # noqa: E402

USDT_BSC, WBNB = "0x55d398326f99059ff775485246999027b3197955", "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c"
ACFG = OrderConfig(
    name="buy-wbnb", chain=56, sell=USDT_BSC, buy=WBNB, sell_amount=Decimal("16"), max_price=Decimal("448.2352"),
    sell_decimals=18, venue="agentic", mode="live",
)


class FakeCli:
    def __init__(self, create=None, logged_in=True):
        self.create, self.is_in = create if create is not None else {"orderId": "o1", "status": 2}, logged_in
        self.open, self.orders, self.created = set(), {}, []

    async def logged_in(self):
        return self.is_in

    async def open_ids(self):
        if isinstance(self.open, Exception):
            raise self.open
        return set(self.open)

    market = Decimal("453.25")

    async def price(self, chain, token):
        self.asked = (chain, token)
        return self.market

    async def create_limit(self, cfg, trigger=None):
        self.created.append(create_limit_args(cfg, trigger))
        if isinstance(self.create, Exception):
            raise self.create
        return self.create

    async def order(self, uid):
        return self.orders[uid]

    async def cancel(self, uid):
        self.cancelled = getattr(self, "cancelled", []) + [uid]
        if getattr(self, "cancel_error", None):
            raise self.cancel_error
        return {"updateNum": 1}


class PlainApi:
    """ふつうの見積もり (署名データなし) だけ返す。Intent の API を呼んだら落ちる"""

    async def quote(self, chain, sell, buy, sell_raw):
        return {
            "fromToken": {"decimal": "18", "tokenSymbol": "USDT"}, "toToken": {"decimal": "18", "tokenSymbol": "WBNB"},
            "toTokenAmount": str(to_raw(Decimal("0.0353"), 18)),
        }


def agentic_engine(tmp_path, cli, cfg=ACFG):
    logs, t = [], [NOW]
    e = AgenticEngine(cfg, "", PlainApi(), StateStore(tmp_path / "s.json"), cli, logs.append, lambda: t[0])
    return e, logs, t


def test_agentic_args_pass_price_and_slippage():
    args = create_limit_args(ACFG)
    assert args[:2] == ["strategy", "create-limit"]
    pairs = dict(zip(args[2::2], args[3::2]))
    assert pairs == {
        "--chain-id": "56", "--from-token": USDT_BSC, "--to-token": WBNB, "--amount": "16",
        "--direction": "buy", "--trigger-price": "448.2352", "--slippage": "0.5",
    }
    sell = OrderConfig(name="s", chain=56, sell=WBNB, buy=USDT_BSC, sell_amount=Decimal("0.5"), min_price=Decimal("500"), sell_decimals=18, venue="agentic")
    assert dict(zip(create_limit_args(sell)[2::2], create_limit_args(sell)[3::2]))["--direction"] == "sell"


def test_agentic_config_rules():
    import dataclasses

    for bad in (dict(resting=True), dict(max_price=None, min_receive=Decimal("1")), dict(chain=137), dict(sell_decimals=None), dict(venue="x")):
        with pytest.raises(ValueError):
            dataclasses.replace(ACFG, **bad).validate()
    ACFG.validate()


async def test_agentic_places_once_then_follows(tmp_path):
    cli = FakeCli()
    e, logs, t = agentic_engine(tmp_path, cli)
    await e.step()
    assert e.state["state"] == SUBMITTED and e.state["order_uid"] == "o1" and len(cli.created) == 1
    assert e.last_look is not None  # 値段は Grafana 用に取れている
    cli.orders["o1"] = {"orderId": "o1", "status": 3}
    t[0] += agentic.FOLLOW_SEC + 1
    await e.step()
    assert e.state["state"] == SUBMITTED and len(cli.created) == 1  # 待機中は置き直さない
    cli.orders["o1"] = {"orderId": "o1", "status": 1, "fromToken": {"tokenAmount": "16"}, "toToken": {"tokenAmount": "0.0357"}}
    t[0] += agentic.FOLLOW_SEC + 1
    await e.step()
    assert e.state["state"] == FILLED_STATE and e.state["bought"] == "0.0357" and e.done
    assert e.store.history("buy-wbnb")[-1]["result"] == "filled"
    await e.step()
    assert len(cli.created) == 1


async def test_agentic_expired_is_replaced_but_cancelled_stops(tmp_path):
    cli = FakeCli()
    e, logs, t = agentic_engine(tmp_path, cli)
    await e.step()
    cli.orders["o1"] = {"orderId": "o1", "status": -7}
    cli.create = {"orderId": "o2", "status": 2}
    t[0] += agentic.FOLLOW_SEC + 1
    await e.step()  # 切れたのを見たら、同じ回に置き直す (空く時間を短く)
    assert e.state["order_uid"] == "o2" and e.store.history("buy-wbnb")[0]["result"] == "expired"
    cli.orders["o2"] = {"orderId": "o2", "status": -2}
    t[0] += agentic.FOLLOW_SEC + 1
    await e.step()
    assert e.state["state"] == STOPPED_STATE and len(cli.created) == 2


async def test_agentic_not_logged_in_waits(tmp_path):
    cli = FakeCli(logged_in=False)
    e, logs, t = agentic_engine(tmp_path, cli)
    await e.step()
    await e.step()
    assert cli.created == [] and e.state["state"] == WATCH and sum("ログインしていない" in x for x in logs) == 1
    cli.is_in = True
    t[0] += agentic.RETRY_SEC + 1
    await e.step()
    assert e.state["state"] == SUBMITTED


async def test_agentic_refused_retries_later(tmp_path):
    cli = FakeCli(create=OnchainosError("no"))
    e, logs, t = agentic_engine(tmp_path, cli)
    await e.step()
    await e.step()
    assert e.state["state"] == WATCH and len(cli.created) == 1  # 待つ間は叩かない


async def test_agentic_unclear_adopts_new_order_or_stops(tmp_path):
    # 返事は読めなかったが、注文は 1 件増えていた -> それを自分の注文として追う (二重に置かない)
    cli = FakeCli(create=OnchainosUnclear("timeout"))
    e, logs, t = agentic_engine(tmp_path, cli)
    orig = cli.create_limit

    async def create_then_appear(cfg, trigger=None):
        cli.open = {"o9"}
        return await orig(cfg, trigger)

    cli.create_limit = create_then_appear
    await e.step()
    assert e.state["state"] == SUBMITTED and e.state["order_uid"] == "o9"

    # 確認もできない -> 止める (人が確かめてから reset)
    cli2 = FakeCli(create=OnchainosUnclear("timeout"))
    e2, logs2, _ = agentic_engine(tmp_path / "b", cli2)
    orig2 = cli2.create_limit

    async def create_then_break(cfg, trigger=None):
        cli2.open = OnchainosUnclear("down")
        return await orig2(cfg, trigger)

    cli2.create_limit = create_then_break
    await e2.step()
    await e2.step()
    assert e2.state["state"] == STOPPED_STATE and len(cli2.created) == 1 and e2.done


async def test_agentic_paper_never_calls_cli(tmp_path):
    e, logs, t = agentic_engine(tmp_path, None)
    await e.step()
    assert e.state["state"] == WATCH and any("ドライラン" in x for x in logs)


async def test_onchainos_reads_json_envelope(monkeypatch):
    cli = agentic.Onchainos("onchainos")
    outs = iter(['noise\n{"ok":true,"data":{"loggedIn":true}}\n', '{"ok":false,"error":"not logged in"}', "garbage"])

    async def fake(args):
        return 0, next(outs)

    monkeypatch.setattr(cli, "_exec", fake)
    assert await cli.logged_in() is True
    with pytest.raises(OnchainosError):
        await cli.run("strategy", "list")
    with pytest.raises(OnchainosUnclear):
        await cli.run("strategy", "list")


OCFG = OrderConfig(
    name="wbnb-dip", chain=56, sell=USDT_BSC, buy=WBNB, sell_amount=Decimal("16"), offset_percent=Decimal("1"), side="buy",
    sell_decimals=18, venue="agentic", mode="live",
)


def test_agentic_offset_config_and_trigger():
    import dataclasses

    OCFG.validate()
    for bad in (dict(side=""), dict(side="up"), dict(offset_percent=Decimal("0")), dict(max_price=Decimal("400")), dict(venue="intent")):
        with pytest.raises(ValueError):
            dataclasses.replace(OCFG, **bad).validate()
    with pytest.raises(ValueError):  # side だけ書いても意味が無い
        dataclasses.replace(ACFG, side="buy").validate()
    assert agentic.trigger_from(OCFG, Decimal("453.25")) == Decimal("448.71750")
    up = dataclasses.replace(OCFG, side="sell")
    assert agentic.trigger_from(up, Decimal("453.25")) == Decimal("457.78250")
    # 丸めは相場から遠い側
    assert agentic.trigger_from(OCFG, Decimal("453.123456789")) <= Decimal("453.123456789") * Decimal("0.99")
    assert agentic.trigger_from(up, Decimal("453.123456789")) >= Decimal("453.123456789") * Decimal("1.01")


async def test_agentic_offset_places_below_market(tmp_path):
    cli = FakeCli()
    e, logs, t = agentic_engine(tmp_path, cli, OCFG)  # 見積もりの値段は 16 / 0.0353 = 453.26
    await e.step()
    pairs = dict(zip(cli.created[0][2::2], cli.created[0][3::2]))
    assert pairs["--direction"] == "buy" and pairs["--trigger-price"] == "448.7175" and cli.asked == (56, WBNB)
    assert e.state["state"] == SUBMITTED and e.state["trigger"] == "448.7175"
    assert e.store.history("wbnb-dip")[-1]["limit_price"] == 448.7175
    # 置いたあとは、相場が動いても置いた値段のまま (Grafana の指値も動かない)
    cli.market = Decimal("500")
    await e.step()
    assert len(cli.created) == 1 and e.state["trigger"] == "448.7175"


async def test_agentic_offset_refuses_when_prices_disagree(tmp_path):
    cli = FakeCli()
    cli.market = Decimal("470")  # 見積もりの値段 (453.26) と 3% 以上ずれている
    e, logs, t = agentic_engine(tmp_path, cli, OCFG)
    await e.step()
    assert cli.created == [] and e.state["state"] == WATCH and any("離れている" in x for x in logs)


RCFG = OrderConfig(
    name="wbnb-dip", chain=56, sell=USDT_BSC, buy=WBNB, sell_amount=Decimal("16"), offset_percent=Decimal("1"), side="buy",
    sell_decimals=18, venue="agentic", mode="live", replace_sec=300, replace_drift_percent=Decimal("0.3"),
)


class MovingApi(PlainApi):
    """見積もりの値段を変えられる (1 WBNB = price USDT)"""

    price = Decimal("453.25")

    async def quote(self, chain, sell, buy, sell_raw):
        q = await super().quote(chain, sell, buy, sell_raw)
        return {**q, "toTokenAmount": str(to_raw(Decimal("16") / self.price, 18))}


def replacing_engine(tmp_path, cli):
    e, logs, t = agentic_engine(tmp_path, cli, RCFG)
    e.api = MovingApi()
    return e, logs, t


def test_agentic_replace_config_rules():
    import dataclasses

    RCFG.validate()
    for bad in (dict(replace_sec=30), dict(replace_drift_percent=Decimal("-1")), dict(offset_percent=None, side="", max_price=Decimal("400"))):
        with pytest.raises(ValueError):
            dataclasses.replace(RCFG, **bad).validate()


async def test_agentic_replace_only_when_drifted(tmp_path):
    cli = FakeCli()
    e, logs, t = replacing_engine(tmp_path, cli)
    await e.step()
    assert e.state["trigger"] == "448.7175"
    cli.orders["o1"] = {"orderId": "o1", "status": 3}
    # 少ししか動いていない (0.1%) -> そのまま
    e.api.price = cli.market = Decimal("453.70")
    t[0] += 301
    await e.step()
    assert not getattr(cli, "cancelled", []) and e.state["order_uid"] == "o1"
    # 1% 上がった -> 取り消しを頼むが、取り消し済みを確かめるまで次は置かない
    e.api.price = cli.market = Decimal("457.80")
    t[0] += 301
    await e.step()
    assert cli.cancelled == ["o1"] and e.state["cancelling"] and len(cli.created) == 1
    await e.step()
    assert len(cli.created) == 1
    cli.orders["o1"] = {"orderId": "o1", "status": -2}
    cli.create = {"orderId": "o2", "status": 2}
    await e.step()
    assert e.state["order_uid"] == "o2" and e.state["trigger"] == "453.222" and "cancelling" not in e.state
    assert [h["result"] for h in e.store.history("wbnb-dip")] == ["replaced", "pending"]


async def test_agentic_replace_fill_wins_over_cancel(tmp_path):
    cli = FakeCli()
    e, logs, t = replacing_engine(tmp_path, cli)
    await e.step()
    cli.orders["o1"] = {"orderId": "o1", "status": 3}
    e.api.price = cli.market = Decimal("460")
    t[0] += 301
    await e.step()
    assert cli.cancelled == ["o1"]
    # 取り消しより先に約定していた -> 約定で終わり。置き直さない
    cli.orders["o1"] = {"orderId": "o1", "status": 1, "fromToken": {"tokenAmount": "16"}, "toToken": {"tokenAmount": "0.0357"}}
    await e.step()
    await e.step()
    assert e.state["state"] == FILLED_STATE and len(cli.created) == 1


async def test_agentic_replace_skips_unless_active_and_handles_refusal(tmp_path):
    cli = FakeCli()
    e, logs, t = replacing_engine(tmp_path, cli)
    await e.step()
    e.api.price = cli.market = Decimal("460")
    # 約定の処理中は触らない
    cli.orders["o1"] = {"orderId": "o1", "status": 0}
    t[0] += 301
    await e.step()
    assert not getattr(cli, "cancelled", [])
    # 取り消しを断られた -> 指値はそのまま (取り消し中の印を残さない)
    cli.orders["o1"] = {"orderId": "o1", "status": 3}
    cli.cancel_error = OnchainosError("no")
    t[0] += 301
    await e.step()
    assert cli.cancelled == ["o1"] and "cancelling" not in e.state and e.state["state"] == SUBMITTED
    # 通ったか分からない -> 印は残し、待機中のままなら後で印を外してやり直す
    cli.cancel_error = OnchainosUnclear("timeout")
    t[0] += 301
    await e.step()
    assert e.state["cancelling"]
    t[0] += agentic.CANCEL_WAIT_SEC + 1
    await e.step()
    assert "cancelling" not in e.state and e.state["state"] == SUBMITTED and len(cli.created) == 1


async def test_agentic_human_cancel_still_stops_with_replace_on(tmp_path):
    cli = FakeCli()
    e, logs, t = replacing_engine(tmp_path, cli)
    await e.step()
    cli.orders["o1"] = {"orderId": "o1", "status": -2}
    t[0] += 301
    await e.step()
    assert e.state["state"] == STOPPED_STATE and len(cli.created) == 1
