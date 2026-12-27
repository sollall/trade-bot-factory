"""同一ブロックでの公開見積もり。秘密鍵・ウォレット接続・送信経路なし。"""
import hashlib
import json
import time
import urllib.request

from tbf.lstdip.chain import MC3, MIN_SQRT, Chain, RpcError, decode_multicall, encode_multicall
from tbf.onchain.abi import decode_words, encode_call
from tbf.onchain.keccak import keccak256

from .engine import RULES, SAT, Tick

URLS = {
    "ethereum": ["https://eth.drpc.org", "https://ethereum-rpc.publicnode.com"],
    "arbitrum": ["https://arbitrum-one-rpc.publicnode.com", "https://arb1.arbitrum.io/rpc"],
}
CHAIN_ID = {"ethereum": 1, "arbitrum": 42161}
ROUTES = {"ethereum": ("mETH", "stETH", "tBTC", "weETH"), "arbitrum": ("Stata",)}
WEETH = "0xcd5fe23c85820f7b72d0926fc9b05b43e359b7ee"
ETHER_POOL = "0x308861a430be4cce5502d0a12724771fc6daf216"
ETHER_NFT = "0x7d5706f6ef3f89b3951e23e557cdfbc3239d4e2c"
QUOTER = "0x61ffe014ba17989e743c5f6cb21bf9697530b21e"
WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
METH = "0xd5f7838f5c461feff7fe49ea5ebaf7728bb0adfa"
STAKING = "0xe3cbd06d7dadb3f4e6557bab7edd924cd1489e8f"
QUEUE = "0x38fdf7b489316e03ed8754ad339cb5c4483fdcf9"
PAUSER = "0x29ab878aed032e2e2c86ff4a9a9b05e3276cf1f8"
ORACLE = "0x8735049f496727f824cc0f2b174d826f5c408192"
LIDO = "0x889edc2edab5f40e902b864ad4d7ade8e412f9b1"
STETH = "0xae7ab96520de3a18e5e111b5eaab095312d7fe84"
STETH_POOL = "0xdc24316b9ae028f1497c275eb9192a3ea0f67022"
TBTC_POOL = "0xb7ecb2aa52aa64a717180e030241bc75cd946726"
BRIDGE = "0x5e4861a80b55f035d899f66772117f00fa0e8e7b"
BTC_USD = "0xf4030086522a5beea4988f8ca5b36dbc97bee88c"
ETH_USD = "0x5f4ec3df9cbd43714fe2740f5e3616155c5b8419"
COMPLETED = "0x" + keccak256(b"RedemptionsCompleted(bytes20,bytes32)").hex()
ARB_WETH = "0x82af49447d8a07e3bd95bd0d56f35241523fbab1"
RETH = "0xec70dcb4a1efa46b8f2d97c310c9c4790ba5ffa8"
STATA = "0x4ce13a79f45c1be00bdabd38b764ac28c082704e"
VAULT = "0xba1333333333a1ba1108e8412f11850a5c319ba9"
BAL_POOL = "0x5418a64e0cdb20548acb394f5d00a089baf02161"
ROUTER = "0xeaedc32a51c510d35ebc11088fd5ff2b47aacf2e"
AAVE = "0x794a61358d6845594f94dc1db02a252b5b4814ad"
AWETH = "0xe50fa9b3c56ffb159cb0fca61f5c9d750e8128c8"


def call(target, sig, *words):
    # Static ABI words, including bytes20 (already left-aligned) and the empty bytes tail.
    values = [int(x, 16) if isinstance(x, str) else x for x in words]
    return target, encode_call(sig, ["uint256"] * len(values), values)


def uni(token_in, token_out, amount):
    return call(QUOTER, "quoteExactInputSingle((address,address,uint256,uint24,uint160))",
                token_in, token_out, amount, 500, 0)


def full_quote(words):
    # Both monitored pools have WETH as token0. The price floor implies a partial swap.
    if len(words) != 4 or not words[0] or words[1] <= MIN_SQRT:
        raise ValueError("Uniswap 全量購入不可")
    return words[0]


class Block:
    def __init__(self, name, height=None, urls=None):
        self.rpc = Chain(name, urls or URLS[name])
        self.historical = height is not None
        header = self.read("eth_getBlockByNumber", [hex(height) if self.historical else "latest", False])
        self.height = int(header["number"], 16)
        self.ts = int(header["timestamp"], 16)
        self.fee = int(header["baseFeePerGas"], 16)
        self.hash = header["hash"]
        if not self.hash or self.fee <= 0 or (self.historical and self.height != height):
            raise ValueError("ブロック情報不正")
        self.check_age()

    def check_age(self):
        if not self.historical and not -10 <= time.time() - self.ts <= 60:
            raise ValueError("ブロック時刻が許容範囲外")

    def read(self, method, params):
        if method not in {"eth_call", "eth_getBlockByNumber", "eth_getLogs"}:
            raise ValueError("読み取り専用")
        return self.rpc._post(self.rpc.rpcs, method, params)

    def batch(self, calls):
        # The chain guard is part of every batch, including when RPC fallback is used.
        args = [call(MC3, "getChainId()"), *calls.values()]
        result = self.read("eth_call", [{"to": MC3, "data": encode_multicall(args)}, hex(self.height)])
        if not isinstance(result, str) or len(result) < 130 or int(result[66:130], 16) != len(args):
            raise ValueError("不完全な Multicall")
        rows = decode_multicall(result)
        if not rows[0][0] or decode_words(rows[0][1]) != [CHAIN_ID[self.rpc.name]]:
            raise ValueError("チェーン不一致")
        return {k: decode_words(v) if ok and len(v) % 64 == 2 else []
                for k, (ok, v) in zip(calls, rows[1:], strict=True)}

    def one(self, *args):
        return self.batch({"out": call(*args)})["out"][0]

    def tick(self, name):
        return Tick(name, self.height, self.ts, block_hash=self.hash)


def eth_calls(states):
    pairs = {
        "queue": call(STAKING, "unstakeRequestsManager()"),
        "pauser": call(STAKING, "pauser()"),
        "oracle": call(QUEUE, "oracle()"),
        "paused": call(PAUSER, "isUnstakeRequestsAndClaimsPaused()"),
        "funded": call(QUEUE, "allocatedETHForClaims()"),
        "requested": call(QUEUE, "latestCumulativeETHRequested()"),
        "lag": call(QUEUE, "numberOfBlocksToFinalize()"),
        "record": call(ORACLE, "latestRecord()"),
        "lstop": call(LIDO, "isPaused()"),
        "bunker": call(LIDO, "isBunkerModeActive()"),
        "last": call(LIDO, "getLastRequestId()"),
        "final": call(LIDO, "getLastFinalizedRequestId()"),
    }
    if not states["mETH"].position:
        pairs.update(mbuy=uni(WETH, METH, RULES["mETH"].size),
                     minimum=call(STAKING, "minimumUnstakeBound()"))
    if states["stETH"].position:
        shares = states["stETH"].position["data"]["shares"]
        pairs["value"] = call(STETH, "getPooledEthByShares(uint256)", shares)
    else:
        pairs.update(sbuy=call(STETH_POOL, "get_dy(int128,int128,uint256)", 0, 1, RULES["stETH"].size),
                     min_st=call(LIDO, "MIN_STETH_WITHDRAWAL_AMOUNT()"),
                     max_st=call(LIDO, "MAX_STETH_WITHDRAWAL_AMOUNT()"))
    if not states["tBTC"].position:
        pairs.update(tbuy=call(TBTC_POOL, "get_dy(int128,int128,uint256)", 0, 1, RULES["tBTC"].size // SAT),
                     params=call(BRIDGE, "redemptionParameters()"),
                     wallet=call(BRIDGE, "activeWalletPubKeyHash()"),
                     eth=call(ETH_USD, "latestRoundData()"), btc=call(BTC_USD, "latestRoundData()"))
    pairs.update(
        wpool=call(WEETH, "liquidityPool()"), wnft=call(ETHER_POOL, "withdrawRequestNFT()"),
        wwrap=call(WEETH, "paused()"), wstop=call(ETHER_POOL, "paused()"),
        wclaims=call(ETHER_NFT, "paused()"), wnext=call(ETHER_NFT, "nextRequestId()"),
        wfinal=call(ETHER_NFT, "lastFinalizedRequestId()"),
    )
    if states["weETH"].position:
        request = states["weETH"].position["data"]["next"]
        pairs.update(wfrozen=call(ETHER_NFT, "frozenRateFor(uint256)", request),
                     wvalid=call(ETHER_NFT, "isValid(uint256)", request))
    else:
        pairs.update(wrate=call(WEETH, "getRate()"),
                     wbuy=call(QUOTER, "quoteExactInputSingle((address,address,uint256,uint24,uint160))",
                               WETH, WEETH, RULES["weETH"].size, 100, 0))
    return pairs


def weeth(b, q, state, t):
    if (q["wpool"][0], q["wnft"][0]) != (int(ETHER_POOL, 16), int(ETHER_NFT, 16)):
        raise ValueError("ether.fi 参照先変更")
    if any(q[key][0] for key in ("wwrap", "wstop", "wclaims")):
        t.reason = "ether.fi 停止"
        return
    t.data = dict(next=q["wnext"][0], final=q["wfinal"][0])
    if not 0 <= t.data["final"] < t.data["next"]:
        raise ValueError("ether.fi キュー不正")
    if state.position:
        if t.data["final"] >= state.position["data"]["next"]:
            if not q["wvalid"] or not q["wfrozen"]:
                t.reason = "代理出金券の有効性・確定率が未確認"
                return
            t.data.update(valid=q["wvalid"][0], frozen=q["wfrozen"][0])
        return
    t.tokens = full_quote(q["wbuy"])
    t.data["rate"] = q["wrate"][0]
    t.payout = t.tokens * t.data["rate"] // 10**18
    t.gas = (b.fee + 10**9) * 1_100_000


def meth(b, q, state, t):
    if (q["queue"][0], q["pauser"][0], q["oracle"][0]) != tuple(int(a, 16) for a in (QUEUE, PAUSER, ORACLE)):
        raise ValueError("mETH 参照先変更")
    if q["paused"][0]:
        t.reason = "mETH 償還停止"
        return
    t.data = dict(funded=q["funded"][0], requested=q["requested"][0],
                  lag=q["lag"][0], final=q["record"][1])
    if state.position:
        return
    t.tokens = full_quote(q["mbuy"])
    if t.tokens < q["minimum"][0] or not 0 <= t.block - t.data["final"] <= 14400:
        t.reason = "mETH 申請下限・オラクル遅延"
        return
    t.payout = b.one(STAKING, "mETHToETH(uint256)", t.tokens)
    t.gas = (b.fee + 10**9) * 700000


def lido(b, q, state, t):
    if q["lstop"][0] or q["bunker"][0]:
        t.reason = "Lido 停止・非常モード"
        return
    t.data = dict(last=q["last"][0], final=q["final"][0])
    if state.position:
        t.data["share_value"] = q["value"][0]
        return
    t.tokens = t.payout = q["sbuy"][0]
    if not q["min_st"][0] <= t.tokens <= q["max_st"][0]:
        t.reason = "Lido 申請単位外"
        return
    t.data["shares"] = b.one(STETH, "getSharesByPooledEth(uint256)", t.tokens)
    if not t.data["shares"]:
        raise ValueError("stETH 口数不明")
    t.gas = (b.fee + 10**9) * 700000


def bitcoin_capacity(wallet, utxo_hash):
    """Thresholdの公開P2WPKHの確認済みmain UTXOだけを照合。見つからなければ見送り。"""
    script = bytes.fromhex("0014" + wallet[2:42])
    key = hashlib.sha256(script).hexdigest()
    with urllib.request.urlopen(f"https://blockstream.info/api/scripthash/{key}/utxo", timeout=8) as res:
        rows = json.load(res)
    for u in rows:
        if u["status"]["confirmed"]:
            packed = (bytes.fromhex(u["txid"])[::-1] + u["vout"].to_bytes(4, "big")
                      + u["value"].to_bytes(8, "big"))
            if int.from_bytes(keccak256(packed), "big") == utxo_hash:
                return u["value"]
    return 0


def completed(b, state, t):
    wallet = state.position["data"]["wallet"]
    # Limit a single backfill to 1000 blocks. Never skip a range on RPC failure.
    end = min(b.height - 6, state.cursor + 1000)
    t.data["scanned"] = state.cursor
    if end <= state.cursor:
        return
    logs = b.read("eth_getLogs", [{"address": BRIDGE, "topics": [COMPLETED, wallet],
                                  "fromBlock": hex(state.cursor + 1), "toBlock": hex(end)}])
    if not isinstance(logs, list):
        raise ValueError("完了ログ不明")
    for log in logs:
        if (not log.get("removed") and log["address"].lower() == BRIDGE
                and log["topics"][:2] == [COMPLETED, wallet]
                and state.cursor < int(log["blockNumber"], 16) <= end):
            t.data.update(completed_wallet=wallet, completion_block=int(log["blockNumber"], 16))
            break
    t.data["scanned"] = end


def usd(row, now):
    round_id, value, _, updated, answered = row
    if answered < round_id or not 0 < value < 2**255 or not 0 <= now - updated <= 7200:
        raise ValueError("ガス換算価格が古い・不正")
    return value


def tbtc(b, q, state, t):
    if state.position:
        completed(b, state, t)
        return
    t.tokens = q["tbuy"][0]
    sats = t.tokens // SAT
    dust, divisor, fee, _, timeout, *_ = q["params"]
    if sats < dust or not q["wallet"][0] or not timeout:
        t.reason = "Threshold 申請下限・ウォレット不明"
        return
    request = sats - (sats // divisor if divisor else 0)
    t.payout = (request - fee) * SAT
    t.gas = (b.fee + 10**9) * 600000 * usd(q["eth"], b.ts) // usd(q["btc"], b.ts)
    wallet = f"0x{q['wallet'][0]:064x}"
    t.data = dict(request_sat=request, wallet=wallet, timeout=timeout, fee_sat=fee)
    # Avoid a Bitcoin RPC on non-candidates. Historical replay must never use today's UTXO.
    if t.skip(check_capacity=False) or b.historical:
        return
    w = b.batch({"w": call(BRIDGE, "wallets(bytes20)", wallet)})["w"]
    if w[7] != 1 or not w[1]:
        t.reason = "Threshold ウォレット停止"
        return
    t.data["free_sat"] = max(0, bitcoin_capacity(wallet, w[1]) - w[2])


def arb_calls():
    return {
        "vault": call(VAULT, "isVaultPaused()"),
        "pool": call(VAULT, "isPoolPaused(address)", BAL_POOL),
        "recovery": call(VAULT, "isPoolInRecoveryMode(address)", BAL_POOL),
        "asset": call(STATA, "asset()"),
        "aToken": call(STATA, "aToken()"),
        "limit": call(STATA, "maxRedeem(address)", VAULT),
        "cash": call(ARB_WETH, "balanceOf(address)", AWETH),
        "virtual": call(AAVE, "getVirtualUnderlyingBalance(address)", ARB_WETH),
        "config": call(AAVE, "getConfiguration(address)", ARB_WETH),
        "rETH": uni(ARB_WETH, RETH, RULES["Stata"].size),
    }


def stata(b, q, state, t):
    if q["vault"][0] or q["pool"][0] or q["recovery"][0]:
        t.reason = "Balancer 停止・復旧モード"
        return
    if (q["asset"][0], q["aToken"][0]) != (int(ARB_WETH, 16), int(AWETH, 16)):
        raise ValueError("Stata 参照先変更")
    config = q["config"][0]
    if not (config & (1 << 56)) or config & (1 << 60):
        t.reason = "Aave 停止"
        return
    amount = full_quote(q["rETH"])
    # The last two words encode offset and length of userData = bytes("").
    t.tokens = b.one(ROUTER, "querySwapSingleTokenExactIn(address,address,address,uint256,address,bytes)",
                     BAL_POOL, RETH, STATA, amount, MC3, 192, 0)
    t.payout = b.one(STATA, "previewRedeem(uint256)", t.tokens)
    t.data = dict(reth=amount, max_shares=q["limit"][0], available=min(q["cash"][0], q["virtual"][0]))
    t.gas = (b.fee + 10**7) * 900000 + 10**14  # L1 データ枠 0.0001 ETH


READERS = {"mETH": meth, "stETH": lido, "tBTC": tbtc, "Stata": stata, "weETH": weeth}


def observe(b, states):
    """一つの経路が読めなくても他の経路の記録は続ける。"""
    net = b.rpc.name
    q = b.batch(eth_calls(states) if net == "ethereum" else arb_calls())
    ticks = []
    for name in ROUTES[net]:
        t = b.tick(name)
        try:
            READERS[name](b, q, states[name], t)
        except (IndexError, KeyError, ValueError, OSError, RpcError, TypeError, OverflowError) as exc:
            t.reason = f"読取失敗 {type(exc).__name__} {str(exc)[:100]}"
        ticks.append(t)
    b.check_age()
    return ticks
