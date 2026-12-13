"""
Solana (chainIndex 501) の指値。Solana には Intent 注文 (置いておける署名つきの注文) が無いので、
見積もりが指値に届いたら、OKX のアグリゲーターの swap で取引を作ってもらい、自分で署名して Solana の RPC に送る。

  WATCH --(見積もり × (1 − slippage) >= 指値)--> swap で取引を作る --> 中身を確かめる --> 署名 --> 試し実行 --> 送る
     ^                                                                                                |
     |                                                                              SUBMITTED / UNSURE (結果待ち)
     +---(失敗・期限切れ)------------------------------------------------------------------+        |
                                                                確定して成功 --> FILLED (終わり。二度と出さない)
                                             残高不足・失敗が重なる・指値より悪い約定・残高の食い違い --> STOPPED (人が見て reset)

EVM の Intent 注文と違う所:
- 置きっぱなしではない。見に行く間隔より短い動きは拾えない
- ネットワーク手数料は自分のウォレットが SOL で払う。取引が失敗しても手数料はかかる
- 取引の署名 (= 取引の ID) は送る前に分かる。送った結果が分からなくても、その署名を RPC に聞けば分かる。
  見つからないときは、その取引が使った blockhash の期限 (ブロックの高さ) を過ぎ、さらに続けて何回か見つからないのを
  確かめるまで次を出さない。出し直す前には、売るトークンの残高が前に送ったときから減っていないことも確かめる (二重に買わない)
- 取引の中身は OKX が作る。返事に書いてある数字だけでなく、試し実行のあとのウォレットの残高 (受け取る量・売る量・SOL の減り・
  口座の持ち主と委任) を自分で読んで、指値どおりかを確かめてから送る

solders (署名と取引の形式) は live の指値があるときだけ読み込む。秘密鍵はログ・状態・例外に出さない
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, Optional

from tbf.http import Http, request_retrying
from tbf.okxlimit.order import (
    FILLED_STATE,
    LIVE,
    NATIVE_SOL,
    R_DRY_RUN,
    R_FILLED,
    R_PENDING,
    R_UNSURE,
    SOLANA_CHAIN,  # noqa: F401  (使う側がここから読めるように)
    STOPPED_STATE,
    SUBMITTED,
    UNSURE,
    WATCH,
    Engine,
    Look,
    OrderConfig,
    _num,
    prices,
    to_raw,
)

WSOL = "So11111111111111111111111111111111111111112"
#: 公開の RPC。流量の制限がきついので、本番では環境変数 ARB_RPC_SOLANA で自分の RPC に差し替える
DEFAULT_RPC = "https://api.mainnet-beta.solana.com"
#: RPC の URL を上書きする環境変数 (tbf/arb・tbf/wickladder の ARB_RPC_<CHAIN> と同じ名付け方)。URL に鍵が入ることがあるのでログに出さない
RPC_ENV = "ARB_RPC_SOLANA"
#: 送った取引が見つからないとき、「確定済みのブロックの高さ」が blockhash の期限をこれだけ過ぎるまでは、死んだと見なさない。
#: RPC の裏のノードが少し遅れていても、生きている取引を「死んだ」と読み違えて二重に買わないための余裕 (約 1 分)
DEAD_MARGIN_BLOCKS = 150
#: チェーンに載って失敗した取引が、合わせてこの回数になったら止める (reset するまでの合計。間に期限切れを挟んでも数え続ける)。
#: 失敗でも手数料がかかるので、出し続けない
MAX_CHAIN_FAILS = 3
#: 期限を過ぎたあと、「見つからない」をこの回数続けて見てから期限切れにする (RPC の返事 1 回だけを信じない)
EXPIRE_CONFIRMATIONS = 3
#: 取引の最低受取量が、見積もりから余裕 (slippage) を引いた量をこれ (%) より大きく下回るなら送らない。
#: 見積もりと swap は別の呼び出しなので、その間の値動きと丸めのぶんだけ許す。
#: 相場が指値よりずっと良いときに、最低受取量だけ指値ぎりぎりまで下げた取引 (挟まれて損をする) を通さないため
MIN_RECEIVE_SLACK_PERCENT = Decimal("0.3")
#: 履歴の「結果」(EVM と同じ言葉にそろえる。failed は Solana だけ = チェーンに載ったが失敗した、
#: below_limit は約定したが受取量が指値か最低受取量を下回った)
R_EXPIRED, R_FAILED, R_INSUFFICIENT, R_BELOW_LIMIT = "expired", "failed", "insufficient", "below_limit"
#: トークンのプログラム (ふつうの SPL Token と Token-2022) と、ウォレットごとのトークン口座 (ATA) を決めるプログラム
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
ATA_PROGRAM = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"
SYSTEM_PROGRAM = NATIVE_SOL

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_INDEX = {c: i for i, c in enumerate(_B58)}


def b58decode(text: str) -> bytes:
    """base58 (Bitcoin の文字の並び) を bytes に。使えない文字があれば ValueError"""
    n = 0
    for ch in text:
        if ch not in _B58_INDEX:
            raise ValueError("base58 ではない")
        n = n * 58 + _B58_INDEX[ch]
    body = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return b"\x00" * (len(text) - len(text.lstrip("1"))) + body


def b58encode(raw: bytes) -> str:
    n, out = int.from_bytes(raw, "big"), ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\x00"))) + out


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def _int(v: Any) -> Optional[int]:
    """最小単位の整数だけを読む。小数や空は None (桁の読み違いで進まない)"""
    try:
        s = str(v).strip()
        return int(s) if s.lstrip("-").isdigit() else None
    except (TypeError, ValueError):
        return None


class RpcError(Exception):
    """Solana の RPC がエラーを返した・返事が読めない。URL は入れない (鍵が入っていることがある)"""


class SolanaRpc:
    """Solana の JSON-RPC。読むだけの呼び出しは 429 / 5xx で取り直す。送信は取り直さない (結果は署名で追う)"""

    def __init__(self, http: Http, url: str = DEFAULT_RPC) -> None:
        self.http, self._url = http, url

    async def _call(self, method: str, params: list, retry: bool = True) -> Any:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, separators=(",", ":"))
        headers = {"Content-Type": "application/json"}
        try:
            if retry:
                status, text = await request_retrying(self.http, "POST", self._url, headers, body)
            else:
                status, text = await self.http.request("POST", self._url, headers, body)
        except Exception as e:  # noqa: BLE001
            # 元の例外は付けない。URL の形が壊れているときなど、例外の文に URL (鍵入りのことがある) が入るため
            raise RpcError(f"{method}: 通信に失敗した ({type(e).__name__})") from None
        try:
            res = json.loads(text)
        except ValueError:
            raise RpcError(f"{method}: 返事が読めない (HTTP {status})") from None
        if not isinstance(res, dict) or res.get("error") or "result" not in res:
            err = res.get("error") if isinstance(res, dict) else None
            msg = err.get("message") if isinstance(err, dict) else err
            raise RpcError(f"{method}: {str(msg)[:300] if msg else f'HTTP {status}'}")
        return res["result"]

    async def latest_blockhash(self) -> tuple[str, int]:
        """新しい blockhash と、それを使った取引が入れるブロックの高さの上限"""
        v = (await self._call("getLatestBlockhash", [{"commitment": "confirmed"}]))["value"]
        return str(v["blockhash"]), int(v["lastValidBlockHeight"])

    async def fee_for_message(self, message_b64: str) -> Optional[int]:
        """この取引のネットワーク手数料 (lamports)。分からなければ None"""
        v = (await self._call("getFeeForMessage", [message_b64, {"commitment": "confirmed"}])).get("value")
        return None if v is None else int(v)

    async def accounts(self, addresses: list[str]) -> list[Optional[dict]]:
        """口座の今の中身 (無ければ None)。data は [base64, "base64"]"""
        res = await self._call("getMultipleAccounts", [addresses, {"encoding": "base64", "commitment": "confirmed"}])
        v = res.get("value") if isinstance(res, dict) else None
        if not isinstance(v, list) or len(v) != len(addresses):
            raise RpcError("getMultipleAccounts: 返事の形が違う")
        return v

    async def simulate(self, tx_b64: str, addresses: list[str]) -> Any:
        """送らずに試す。返り値は RPC の value そのまま (通ったかの判定は simulation_passed)。
        accounts に、試したあとの addresses の口座の中身が同じ順で入る"""
        opts = {"encoding": "base64", "sigVerify": True, "commitment": "confirmed", "accounts": {"encoding": "base64", "addresses": addresses}}
        res = await self._call("simulateTransaction", [tx_b64, opts])
        return res.get("value") if isinstance(res, dict) else None

    async def send(self, tx_b64: str) -> str:
        opts = {"encoding": "base64", "preflightCommitment": "confirmed"}
        return str(await self._call("sendTransaction", [tx_b64, opts], retry=False))

    async def block_height(self) -> int:
        """確定済み (finalized) のブロックの高さ。取引の期限切れは、これで判定する"""
        return int(await self._call("getBlockHeight", [{"commitment": "finalized"}]))

    async def signature_status(self, signature: str) -> Optional[dict]:
        v = (await self._call("getSignatureStatuses", [[signature], {"searchTransactionHistory": True}])).get("value") or [None]
        return v[0]

    async def transaction(self, signature: str) -> Optional[dict]:
        opts = {"encoding": "json", "commitment": "finalized", "maxSupportedTransactionVersion": 0}
        return await self._call("getTransaction", [signature, opts])


class SolanaSigner:
    """Solana の取引に署名する。秘密鍵は環境変数からだけ読み、外に出さない"""

    def __init__(self, secret: str) -> None:
        try:
            from solders.keypair import Keypair
        except ImportError:
            raise RuntimeError("solders が入っていない。uv sync で入れる") from None
        try:
            s = secret.strip()
            kp = Keypair.from_bytes(bytes(json.loads(s))) if s.startswith("[") else Keypair.from_base58_string(s)
        except Exception:  # noqa: BLE001
            # 元の例外は付けない (鍵の中身がメッセージに入らないように)
            raise ValueError("Solana の秘密鍵が読めない (base58 の 64 バイトの鍵か、64 個の数字の配列)") from None
        self._kp = kp
        self.address = str(kp.pubkey())

    def __repr__(self) -> str:
        return f"SolanaSigner({self.address})"

    def sign(self, tx, blockhash: str):
        """取引の recentBlockhash だけを新しいものに差し替えて署名する。ほかは OKX が返したまま。
        署名するのは「必要な署名が自分の 1 つだけ」と確かめた取引だけ (check_tx)"""
        from solders.hash import Hash
        from solders.message import Message, MessageV0
        from solders.transaction import VersionedTransaction

        m, bh = tx.message, Hash.from_string(blockhash)
        if isinstance(m, MessageV0):
            new = MessageV0(m.header, m.account_keys, bh, m.instructions, m.address_table_lookups)
        else:
            h = m.header
            new = Message.new_with_compiled_instructions(
                h.num_required_signatures, h.num_readonly_signed_accounts, h.num_readonly_unsigned_accounts,
                m.account_keys, bh, m.instructions,
            )
        return VersionedTransaction(new, [self._kp])


def decode_tx(data: str):
    """swap の tx.data を取引に戻す。OKX の文書は base58 と base64 で食い違っているので、base58 を先に試し、だめなら base64。
    どちらでも読めなければ ValueError (docs/okxlimit.md の「まだ確かめていないこと」)"""
    from solders.transaction import VersionedTransaction

    for decode in (b58decode, lambda s: base64.b64decode(s, validate=True)):
        try:
            raw = decode(str(data).strip())
            tx = VersionedTransaction.from_bytes(raw)
        except Exception:  # noqa: BLE001
            continue
        # 読めた気がしただけ (別の符号化をたまたま通った) を除く: 書き戻して同じになるものだけ
        if bytes(tx) == raw:
            return tx
    raise ValueError("tx.data を Solana の取引として読めない (base58 でも base64 でもない)")


def message_b64(tx) -> str:
    """getFeeForMessage に渡す形"""
    from solders.message import to_bytes_versioned

    return _b64(to_bytes_versioned(tx.message))


def check_swap(cfg: OrderConfig, wallet: str, swap: dict, look: Look) -> tuple[list[str], Optional[int]]:
    """
    swap の返事が頼んだ通りか。問題があれば理由を返す (空なら OK)。2 つ目は tx.minReceiveAmount (最小単位)。
    取引を作るのは OKX なので、誰の・何を・幾ら・最低いくら受け取るかを自分の目で確かめる
    """
    rr, tx = swap.get("routerResult") or {}, swap.get("tx") or {}
    ft, tt = rr.get("fromToken") or {}, rr.get("toToken") or {}
    bad = []
    if ft.get("tokenContractAddress") != cfg.sell or tt.get("tokenContractAddress") != cfg.buy:
        bad.append(f"売る・買うトークンが設定と違う ({ft.get('tokenContractAddress')} -> {tt.get('tokenContractAddress')})")
    if _int(rr.get("fromTokenAmount")) != look.sell_raw:
        bad.append(f"売る量が設定と違う ({rr.get('fromTokenAmount')})")
    if _int(ft.get("decimal")) != look.sell_decimals or _int(tt.get("decimal")) != look.buy_decimals:
        bad.append("トークンの桁数が見積もりと違う")
    if tx.get("from") != wallet:
        bad.append(f"取引の送り主が自分のウォレットではない ({tx.get('from')})")
    if cfg.settlement_contract and tx.get("to") != cfg.settlement_contract:
        bad.append(f"取引の宛先が設定 (settlement_contract) と違う ({tx.get('to')})")
    min_raw = _int(tx.get("minReceiveAmount"))
    if min_raw is None:
        bad.append(f"最低受取量 (tx.minReceiveAmount) が読めない ({tx.get('minReceiveAmount')!r})")
    elif min_raw < look.need_raw:
        bad.append(f"最低受取量が指値に届いていない ({min_raw} < {look.need_raw})")
    elif min_raw < look.signed_min_raw * (1 - MIN_RECEIVE_SLACK_PERCENT / 100):
        # look.signed_min_raw は「見積もり × (1 − slippage)」。頼んだ余裕より大きく下げた最低受取量は受け入れない
        bad.append(f"最低受取量が見積もりから大きく下がっている ({min_raw} < 見積もりから余裕を引いた {look.signed_min_raw})")
    try:
        impact = abs(Decimal(str(rr.get("priceImpactPercent"))))
        if not impact.is_finite():
            raise InvalidOperation
        if impact > Decimal(cfg.max_price_impact_percent):
            bad.append(f"値段への影響が大きい ({rr.get('priceImpactPercent')}% / 上限 {cfg.max_price_impact_percent}%)")
    except InvalidOperation:
        bad.append(f"値段への影響 (priceImpactPercent) が読めない ({rr.get('priceImpactPercent')!r})")
    for side, tok in (("fromToken", ft), ("toToken", tt)):
        if tok.get("isHoneyPot"):
            bad.append(f"{side} が honeypot と判定されている")
    return bad, min_raw


def check_tx(tx, wallet: str) -> list[str]:
    """復元した取引に署名してよいか。必要な署名が 1 つだけで、それ (= 手数料の払い手) が自分のウォレット"""
    h, keys = tx.message.header, tx.message.account_keys
    bad = []
    if h.num_required_signatures != 1:
        bad.append(f"署名が {h.num_required_signatures} 個要る取引 (自分 1 人で署名する取引だけを送る)")
    if not keys or str(keys[0]) != wallet:
        bad.append(f"署名者 (手数料の払い手) が自分のウォレットではない ({keys[0] if keys else None})")
    return bad


def simulation_passed(sim: Any) -> bool:
    """試し実行が通ったか。返事が空・形が違うものは「通った」にしない (err が「ある」うえで null のときだけ)"""
    return isinstance(sim, dict) and "err" in sim and sim["err"] is None


def ata_address(wallet: str, mint: str, token_program: str) -> str:
    """ウォレットの、そのミントのトークン口座 (ATA) のアドレス"""
    from solders.pubkey import Pubkey

    seeds = [bytes(Pubkey.from_string(x)) for x in (wallet, token_program, mint)]
    return str(Pubkey.find_program_address(seeds, Pubkey.from_string(ATA_PROGRAM))[0])


def _data(acc: dict) -> bytes:
    d = acc["data"]
    if not (isinstance(d, list) and len(d) == 2 and d[1] == "base64"):
        raise ValueError("口座の data が base64 ではない")
    return base64.b64decode(d[0], validate=True)


def mint_info(acc: Optional[dict]) -> tuple[str, int]:
    """ミントの口座から (トークンのプログラム, 桁数)。SPL Token か Token-2022 のミントでなければ ValueError"""
    if not isinstance(acc, dict) or acc.get("owner") not in (TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
        raise ValueError("トークンのミントではない")
    raw = _data(acc)
    if len(raw) < 82 or (acc["owner"] == TOKEN_PROGRAM and len(raw) != 82):
        raise ValueError("ミントの口座の長さが違う")
    return acc["owner"], raw[44]


@dataclass(frozen=True)
class TokenAccount:
    mint: str
    owner: str
    amount: int
    delegate: Optional[str]
    state: int  # 1 = 使える、2 = 凍結
    close_authority: Optional[str]


def token_account(acc: Optional[dict], program: str) -> TokenAccount:
    """トークン口座の中身 (SPL Token の決まった並び。Token-2022 も頭の 165 バイトは同じ)。形が違えば ValueError"""
    if not isinstance(acc, dict) or acc.get("owner") != program:
        raise ValueError("トークン口座ではない (持ち主のプログラムが違う)")
    raw = _data(acc)
    if len(raw) < 165 or (program == TOKEN_PROGRAM and len(raw) != 165) or (len(raw) > 165 and raw[165] != 2):
        raise ValueError("トークン口座の長さか種類が違う")

    def opt_key(tag_at: int) -> Optional[str]:
        tag = int.from_bytes(raw[tag_at : tag_at + 4], "little")
        if tag not in (0, 1):
            raise ValueError("トークン口座の並びが違う")
        return b58encode(raw[tag_at + 4 : tag_at + 36]) if tag else None

    return TokenAccount(
        mint=b58encode(raw[0:32]), owner=b58encode(raw[32:64]), amount=int.from_bytes(raw[64:72], "little"),
        delegate=opt_key(72), state=raw[108], close_authority=opt_key(129),
    )


@dataclass(frozen=True)
class Balances:
    """送る前に読んだ、ウォレットの今の残高 (最小単位)"""

    buy: int  # 買うトークン (口座がまだ無ければ 0)
    sell: int
    lamports: int


def _clean(bad: list[str], name: str, acc: TokenAccount, mint: str, wallet: str) -> None:
    """トークン口座が自分のもので、余計な権限が付いていないか"""
    if acc.mint != mint or acc.owner != wallet:
        bad.append(f"{name}口座のトークンか持ち主が違う")
    if acc.delegate is not None:
        bad.append(f"{name}口座に委任 (delegate) が付いている")
    if acc.close_authority is not None:
        bad.append(f"{name}口座に閉じる権限 (close authority) が付いている")
    if acc.state != 1:
        bad.append(f"{name}口座が使える状態ではない (凍結など)")


def balances_before(cfg: OrderConfig, wallet: str, programs: tuple[str, str], pre: list) -> tuple[list[str], Optional[Balances]]:
    """送る前の [買う側のトークン口座, 売る側のトークン口座, ウォレット本体] を読む。問題があれば理由を返す (空なら OK)。
    買う側の口座はまだ無くてよい (最初の取引で作られる)。売る側は無ければ進まない"""
    buy_prog, sell_prog = programs
    try:
        pre_buy = token_account(pre[0], buy_prog) if pre[0] is not None else None
        pre_sell = token_account(pre[1], sell_prog)
        lamports = int(pre[2]["lamports"])
    except (ValueError, KeyError, TypeError, IndexError) as e:
        return [f"送る前の口座が読めない (売るトークンの口座が無い?): {e}"], None
    bad: list[str] = []
    if pre_buy is not None:
        _clean(bad, "送る前の買う側の", pre_buy, cfg.buy, wallet)
    _clean(bad, "送る前の売る側の", pre_sell, cfg.sell, wallet)
    return bad, Balances(buy=pre_buy.amount if pre_buy else 0, sell=pre_sell.amount, lamports=lamports)


def check_after(
    cfg: OrderConfig, wallet: str, need_raw: int, sell_raw: int, programs: tuple[str, str], before: Balances, post: Any
) -> list[str]:
    """
    取引の中身を、結果で確かめる。post は試し実行のあとの [買う側のトークン口座, 売る側のトークン口座, ウォレット本体]。
    問題があれば理由を返す (空なら OK)。読めない・形が違うものは通さない

    - 買うトークンの増え >= 指値の必要量
    - 売るトークンの減り <= 売る量
    - SOL の減り <= 手数料の上限 + 口座を作る費用の上限
    - どちらのトークン口座も、持ち主が自分のまま・委任 (delegate) も閉じる権限も付いていない・凍結されていない
    - ウォレット本体が、ほかのプログラムの持ち物に変えられていない
    """
    buy_prog, sell_prog = programs
    try:
        if not (isinstance(post, list) and len(post) == 3):
            raise ValueError("試し実行のあとの口座が返ってこない")
        post_buy, post_sell = token_account(post[0], buy_prog), token_account(post[1], sell_prog)
        post_lamports, post_owner = int(post[2]["lamports"]), post[2]["owner"]
    except (ValueError, KeyError, TypeError) as e:
        return [f"試し実行のあとの口座が読めない: {e}"]
    bad: list[str] = []
    _clean(bad, "試し実行のあとの買う側の", post_buy, cfg.buy, wallet)
    _clean(bad, "試し実行のあとの売る側の", post_sell, cfg.sell, wallet)
    gain, spent, sol = post_buy.amount - before.buy, before.sell - post_sell.amount, before.lamports - post_lamports
    if gain < need_raw:
        bad.append(f"試し実行で受け取る量が指値に届かない ({gain} < {need_raw})")
    if spent > sell_raw:
        bad.append(f"試し実行で売る量が多すぎる ({spent} > {sell_raw})")
    limit = cfg.max_fee_lamports + cfg.max_account_cost_lamports
    if sol > limit:
        bad.append(f"試し実行で SOL が減りすぎる ({sol} lamports > 上限 {limit})")
    if post_owner != SYSTEM_PROGRAM:
        bad.append(f"ウォレット本体の持ち主がほかのプログラムに変えられる ({post_owner})")
    return bad


def insufficient(err: Any, logs: Any = None) -> bool:
    """残高が足りない失敗か (出し直しても無駄なもの)。手数料の SOL が無い・売るトークンが足りない"""
    text = json.dumps(err) if not isinstance(err, str) else err
    # InvalidAccountForFee: 手数料の払い手に SOL が 1 つも無い (公開の RPC で、空のウォレットを試して確かめた返事)
    if any(k in text for k in ("InsufficientFunds", "AccountNotFound", "InvalidAccountForFee")):
        return True
    return any(k in str(line).lower() for line in (logs or []) for k in ("insufficient funds", "insufficient lamports"))


@dataclass(frozen=True)
class Fill:
    """確定した取引から読んだもの (最小単位)。読めなかったものは None"""

    bought_raw: Optional[int]
    sold_raw: Optional[int]
    fee_lamports: Optional[int]


def read_fill(info: Optional[dict], wallet: str, sell: str, buy: str) -> Fill:
    """getTransaction の返事から、ウォレットのトークンの残高の前後の差を読む
    (pre/postTokenBalances の、持ち主がウォレットで、そのミントの口座の合計)"""
    meta = (info or {}).get("meta") or {}
    if not meta:
        return Fill(None, None, None)

    def delta(mint: str) -> Optional[int]:
        def total(rows) -> int:
            return sum(
                int((r.get("uiTokenAmount") or {}).get("amount", 0)) for r in rows or [] if r.get("owner") == wallet and r.get("mint") == mint
            )

        if "preTokenBalances" not in meta or "postTokenBalances" not in meta:
            return None
        return total(meta["postTokenBalances"]) - total(meta["preTokenBalances"])

    try:
        bought, spent = delta(buy), delta(sell)
    except (TypeError, ValueError, AttributeError):
        bought = spent = None
    return Fill(
        bought_raw=bought if bought is not None and bought > 0 else None,
        sold_raw=-spent if spent is not None and spent < 0 else None,
        fee_lamports=_int(meta.get("fee")),
    )


@dataclass
class SolanaEngine(Engine):
    """Solana の指値 1 つ。外から見た形 (状態・履歴・metrics) は EVM の Engine と同じ。signer が None なら paper"""

    rpc: Optional[SolanaRpc] = None
    # (買う側, 売る側) のトークンのプログラム。ミントから 1 度だけ調べる
    _programs: Optional[tuple[str, str]] = field(default=None, repr=False)

    @property
    def below_limit(self) -> bool:
        """約定したが、受取量が指値か最低受取量を下回った (tbf/okxlimit/metrics.py がアラート用に出す)"""
        return bool(self.state.get("below_limit"))

    async def _quote(self) -> tuple[dict, Look]:
        c = self.cfg
        # 桁数は設定に書いたものだけを使う (OKX の返事では決めない)。返事と違えば進まない
        self._sell_decimals = c.sell_decimals
        sell_raw = to_raw(c.sell_amount, c.sell_decimals)
        quote = await self.api.quote(c.chain, c.sell, c.buy, sell_raw)
        ft, tt = quote["fromToken"], quote["toToken"]
        if _int(ft.get("decimal")) != c.sell_decimals or _int(tt.get("decimal")) != c.buy_decimals:
            # 桁を間違えると売る量や指値が桁違いになる
            raise ValueError(
                f"{c.name}: トークンの桁数が合わない (設定 売り {c.sell_decimals} / 買い {c.buy_decimals}、"
                f"OKX 売り {ft.get('decimal')} / 買い {tt.get('decimal')})"
            )
        quoted_raw = int(quote["toTokenAmount"])
        with localcontext() as ctx:
            ctx.prec = 80
            # swap に頼む余裕 (slippage) を引いた受取量の見込み。本当の最低受取量は swap の返事と試し実行で確かめ直す
            est_min = int(Decimal(quoted_raw) * (1 - Decimal(c.slippage_percent) / 100))
        look = Look(
            sell_raw=sell_raw,
            signed_min_raw=max(est_min, 0),
            quoted_raw=quoted_raw,
            need_raw=to_raw(c.min_receive_amount(), c.buy_decimals, round_up=True),
            sell_decimals=c.sell_decimals,
            buy_decimals=c.buy_decimals,
            sell_symbol=ft.get("tokenSymbol", "?"),
            buy_symbol=tt.get("tokenSymbol", "?"),
        )
        self.prev_look = self.last_look
        self.last_look, self.last_quote_at = look, self.clock()
        return quote, look

    async def settle(self) -> bool:
        """送った取引の結果を見るだけで、新しくは送らない。新しく送ってよい状態 (見張り) なら True"""
        st = self.state
        if st["state"] in (SUBMITTED, UNSURE):
            await self._follow(st)
        return self.state["state"] == WATCH

    def _stop(self, reason: str, **fields) -> None:
        self.store.put(self.cfg.name, state=STOPPED_STATE, reason=reason, **fields)
        self.log(f"{self.cfg.name}: {reason}。この指値は止めた (直したら reset で戻す)")

    async def _token_programs(self) -> Optional[tuple[str, str]]:
        """ミントをチェーンで読み、トークンのプログラムを知る。桁数が設定と違えば None (送らない)"""
        if self._programs is None:
            c = self.cfg
            (bp, bd), (sp, sd) = (mint_info(a) for a in await self.rpc.accounts([c.buy, c.sell]))
            if (sd, bd) != (c.sell_decimals, c.buy_decimals):
                self.log(f"{c.name}: 送らない: チェーンのミントの桁数が設定と違う (売り {sd} / 買い {bd})")
                return None
            self._programs = (bp, sp)
        return self._programs

    async def _watch(self) -> None:
        c = self.cfg
        _, look = await self._quote()
        if not look.hit:
            self._dry_hit = False
            self.log(f"{c.name}: 待ち  {look.text()}")
            return
        if self.signer is None:
            self.log(f"{c.name}: 指値に届いた (paper なので取引を作らない・送らない)  {look.text()}")
            if not self._dry_hit:
                # 本番ならここで取引を作って送っていた。Grafana の履歴で見られるように、届いた瞬間を 1 行残す
                self._dry_hit = True
                pr = prices(c, look)
                self.store.record(
                    c.name, dry=True, uid="", result=R_DRY_RUN, at=round(self.clock(), 3),
                    limit_price=_num(pr.limit), signed_price=_num(pr.signed), quoted_price=_num(pr.quoted),
                )
            return
        if NATIVE_SOL in (c.sell, c.buy):
            # 設定の読み込みでも断っている。ここは念のため (試し実行の照合がトークン口座の形でしかできない)
            self.log(f"{c.name}: 送らない: ネイティブの SOL の指値は live では出せない")
            return
        swap = await self.api.swap(c.chain, c.sell, c.buy, look.sell_raw, self.wallet, c.slippage_percent)
        problems, min_raw = check_swap(c, self.wallet, swap, look)
        tx = None
        if not problems:
            try:
                tx = decode_tx((swap.get("tx") or {}).get("data") or "")
            except ValueError as e:
                problems = [str(e)]
            else:
                problems = check_tx(tx, self.wallet)
        if problems:
            self.log(f"{c.name}: 指値に届いたが署名しない: " + " / ".join(problems))
            return
        try:
            programs = await self._token_programs()
        except ValueError as e:
            self.log(f"{c.name}: 送らない: ミントが読めない ({e})")
            return
        if programs is None:
            return
        watched = [ata_address(self.wallet, c.buy, programs[0]), ata_address(self.wallet, c.sell, programs[1]), self.wallet]
        problems, before = balances_before(c, self.wallet, programs, await self.rpc.accounts(watched))
        if problems:
            self.log(f"{c.name}: 指値に届いたが署名しない: " + " / ".join(problems))
            return
        st = self.state
        last = st.get("sell_before")
        if last is not None and before.sell < int(last):
            # 前に送った取引は「載らなかった・失敗した」はずなのに、売るトークンが減っている。実は通っていた疑い
            self._stop(
                f"売るトークンの残高が、前に送ったとき ({last}) より減っている ({before.sell})。前の取引が通っていた疑いがある。"
                "ウォレットの履歴を確かめる",
                sell_before=last,
            )
            return
        blockhash, last_valid = await self.rpc.latest_blockhash()
        signed = self.signer.sign(tx, blockhash)
        fee = await self.rpc.fee_for_message(message_b64(signed))
        if fee is None or fee > c.max_fee_lamports:
            self.log(f"{c.name}: 指値に届いたが送らない: ネットワーク手数料が上限を超えるか分からない ({fee} lamports / 上限 {c.max_fee_lamports})")
            return
        wire = _b64(bytes(signed))
        sim = await self.rpc.simulate(wire, watched)
        if not simulation_passed(sim):
            err, logs = (sim.get("err"), sim.get("logs")) if isinstance(sim, dict) else (None, None)
            if err is not None and insufficient(err, logs):
                self._stop("試し実行で失敗: 残高が足りない (売るトークンか、手数料の SOL)")
            else:
                self.log(f"{c.name}: 指値に届いたが送らない: 試し実行で失敗か、返事が読めない ({json.dumps(err)[:200]})")
            return
        problems = check_after(c, self.wallet, look.need_raw, look.sell_raw, programs, before, sim.get("accounts"))
        if problems:
            self.log(f"{c.name}: 指値に届いたが送らない: " + " / ".join(problems))
            return
        sig = str(signed.signatures[0])
        look = replace(look, signed_min_raw=min_raw)
        # ここから先で失敗すると、取引が出たかどうか分からない。先に署名 (取引の ID)・期限・送る前の残高を書いてから送る
        track = dict(
            order_uid=sig, last_valid=last_valid, sell_raw=look.sell_raw, min_raw=min_raw, need_raw=look.need_raw,
            fails=int(st.get("fails", 0)), sell_before=before.sell, missing=0,
        )
        self.store.put(c.name, state=UNSURE, **track)
        pr = prices(c, look)
        entry = dict(
            at=round(self.clock(), 3), last_valid=last_valid, limit_price=_num(pr.limit), signed_price=_num(pr.signed), quoted_price=_num(pr.quoted),
        )
        try:
            await self.rpc.send(wire)
        except Exception:
            # 出たかどうか分からない (状態は UNSURE のまま。次の回から署名で結果を追う)
            self.store.record(c.name, uid=sig, result=R_UNSURE, **entry)
            raise
        self.store.record(c.name, uid=sig, result=R_PENDING, **entry)
        self.store.put(c.name, state=SUBMITTED, **track)
        self.log(f"{c.name}: 取引を送った  {look.text()}  手数料 {fee} lamports  署名 {sig}")

    async def _follow(self, st: dict) -> None:
        c, sig = self.cfg, st["order_uid"]
        fails = int(st.get("fails", 0))
        # 見張りに戻っても持ち越すもの: 失敗の回数と、送る前の売るトークンの残高 (出し直す前に、減っていないか確かめる)
        keep = {"fails": fails, **({"sell_before": st["sell_before"]} if st.get("sell_before") is not None else {})}
        # 先に高さ、あとで状態を聞く。逆だと「見つからない」と聞いたあとで載った取引を、期限切れと読み違える
        height = await self.rpc.block_height()
        status = await self.rpc.signature_status(sig)
        now = round(self.clock(), 3)
        if status is None:
            if height <= int(st["last_valid"]) + DEAD_MARGIN_BLOCKS:
                self.log(f"{c.name}: 結果待ち (まだ載っていない。期限のブロック {st['last_valid']} / 今 {height})  署名 {sig}")
                return
            missing = int(st.get("missing", 0)) + 1
            if missing < EXPIRE_CONFIRMATIONS:
                # 期限は過ぎたが、「見つからない」1 回だけでは信じない (遅れた RPC が答えることがある)
                self.store.put(c.name, **{**st, "missing": missing})
                self.log(f"{c.name}: 結果待ち (期限は過ぎた。見つからないのを {missing}/{EXPIRE_CONFIRMATIONS} 回確かめた)  署名 {sig}")
                return
            self.store.close(c.name, sig, result=R_EXPIRED, closed_at=now)
            self.store.put(c.name, state=WATCH, **keep)
            self.log(f"{c.name}: 取引は載らずに期限が切れた。見張りに戻る  署名 {sig}")
            return
        if status.get("confirmationStatus") != "finalized":
            if st.get("missing"):
                self.store.put(c.name, **{**st, "missing": 0})
            self.log(f"{c.name}: 結果待ち (載った。確定を待つ: {status.get('confirmationStatus')})  署名 {sig}")
            return
        try:
            fill = read_fill(await self.rpc.transaction(sig), self.wallet, c.sell, c.buy)
        except Exception as e:  # noqa: BLE001
            # 結果 (成功か失敗か) はもう分かっている。細かい数字が読めないだけで、結果の記録を落とさない
            self.log(f"{c.name}: 確定した取引の中身が読めない ({type(e).__name__})。控えめな値で記録する")
            fill = Fill(None, None, None)
        if status.get("err") is not None:
            err = json.dumps(status["err"])[:200]
            fails += 1
            keep["fails"] = fails
            if insufficient(status["err"]):
                result, reason = R_INSUFFICIENT, "残高が足りない (売るトークンか、手数料の SOL)"
            elif fails >= MAX_CHAIN_FAILS:
                # 回数は reset するまでの合計 (間に期限切れを挟んでも数え続ける)
                result, reason = R_FAILED, f"取引の失敗が合わせて {fails} 回になった (失敗でも手数料がかかる)"
            else:
                result, reason = R_FAILED, ""
            self.store.close(c.name, sig, result=result, closed_at=now, fee_lamports=fill.fee_lamports)
            if reason:
                self.store.put(c.name, state=STOPPED_STATE, order_uid=sig, reason=reason)
                self.log(f"{c.name}: 取引が失敗した ({err})。{reason}。この指値は止めた (直したら reset で戻す)  署名 {sig}")
            else:
                self.store.put(c.name, state=WATCH, **keep)
                self.log(f"{c.name}: 取引が失敗した ({err})。手数料 {fill.fee_lamports} lamports。見張りに戻る  署名 {sig}")
            return
        # 成功。受け取った量はチェーンの記録から。読めなければ最低受取量 (これ未満では成功しないはず) を控えめな値として使う
        source = "chain" if fill.bought_raw is not None else "min_receive"
        bought = fill.bought_raw if fill.bought_raw is not None else int(st["min_raw"])
        sold = fill.sold_raw if fill.sold_raw is not None else int(st["sell_raw"])
        done = dict(
            order_uid=sig, sold=str(sold), bought=str(bought), bought_source=source, fee_lamports=fill.fee_lamports,
            sell_raw=st.get("sell_raw"), min_raw=st.get("min_raw"), need_raw=st.get("need_raw"),
        )
        floor = max(int(st["min_raw"]), int(st.get("need_raw") or 0))
        if source == "chain" and (bought < floor or sold > int(st["sell_raw"])):
            # あってはならない: 取引に入っているはずの最低受取量や、指値を割って約定した。買い直しはしない。人が見る
            reason = f"約定したが、指値より悪い (受取 {bought} < 下限 {floor}、または 売り {sold} > {st['sell_raw']})。取引の中身が返事と違った疑い"
            self.store.close(c.name, sig, result=R_BELOW_LIMIT, closed_at=now, bought=str(bought), bought_source=source, fee_lamports=fill.fee_lamports)
            self.store.put(c.name, state=STOPPED_STATE, reason=reason, below_limit=True, **done)
            self.log(f"{c.name}: !!! {reason}。この指値は止めた (reset すると、もう一度買う)  署名 {sig}")
            return
        self.store.close(c.name, sig, result=R_FILLED, closed_at=now, bought=str(bought), bought_source=source, fee_lamports=fill.fee_lamports)
        self.store.put(c.name, state=FILLED_STATE, **done)
        note = "" if source == "chain" else " (チェーンから読めなかったので最低受取量)"
        self.log(f"{c.name}: 約定  売り {sold} / 受取 {bought}{note} (最小単位)  手数料 {fill.fee_lamports} lamports  署名 {sig}")
