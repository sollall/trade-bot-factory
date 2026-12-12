"""
Solana (chainIndex 501) の指値。Solana には Intent 注文 (置いておける署名つきの注文) が無いので、
見積もりが指値に届いたら、OKX のアグリゲーターの swap で取引を作ってもらい、自分で署名して Solana の RPC に送る。

  WATCH --(見積もり × (1 − slippage) >= 指値)--> swap で取引を作る --> 中身を確かめる --> 署名 --> 試し実行 --> 送る
     ^                                                                                                |
     |                                                                              SUBMITTED / UNSURE (結果待ち)
     +---(失敗・期限切れ)------------------------------------------------------------------+        |
                                                                確定して成功 --> FILLED (終わり。二度と出さない)
                                             残高不足・続けて失敗 --> STOPPED (人が直して reset)

EVM の Intent 注文と違う所:
- 置きっぱなしではない。見に行く間隔より短い動きは拾えない
- ネットワーク手数料は自分のウォレットが SOL で払う。取引が失敗しても手数料はかかる
- 取引の署名 (= 取引の ID) は送る前に分かる。送った結果が分からなくても、その署名を RPC に聞けば分かる。
  見つからないときは、その取引が使った blockhash の期限 (ブロックの高さ) を過ぎるまで次を出さない (二重に買わない)

solders (署名と取引の形式) は live の指値があるときだけ読み込む。秘密鍵はログ・状態・例外に出さない
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, Optional

from tbf.http import Http, request_retrying
from tbf.okxlimit.order import (
    FILLED_STATE,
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

#: ネイティブの SOL を指す OKX のアドレス (システムプログラム)。wSOL とは別
NATIVE_SOL = "11111111111111111111111111111111"
WSOL = "So11111111111111111111111111111111111111112"
#: 公開の RPC。流量の制限がきついので、本番では環境変数 ARB_RPC_SOLANA で自分の RPC に差し替える
DEFAULT_RPC = "https://api.mainnet-beta.solana.com"
#: RPC の URL を上書きする環境変数 (tbf/arb・tbf/wickladder の ARB_RPC_<CHAIN> と同じ名付け方)。URL に鍵が入ることがあるのでログに出さない
RPC_ENV = "ARB_RPC_SOLANA"
#: 送った取引が見つからないとき、「確定済みのブロックの高さ」が blockhash の期限をこれだけ過ぎるまでは、死んだと見なさない。
#: RPC の裏のノードが少し遅れていても、生きている取引を「死んだ」と読み違えて二重に買わないための余裕 (約 1 分)
DEAD_MARGIN_BLOCKS = 150
#: チェーンに載って失敗した取引が続けてこの回数になったら止める。失敗でも手数料がかかるので、出し続けない
MAX_CHAIN_FAILS = 3
#: 履歴の「結果」(EVM と同じ言葉にそろえる。failed は Solana だけ = チェーンに載ったが失敗した)
R_EXPIRED, R_FAILED, R_INSUFFICIENT = "expired", "failed", "insufficient"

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
        if retry:
            status, text = await request_retrying(self.http, "POST", self._url, headers, body)
        else:
            status, text = await self.http.request("POST", self._url, headers, body)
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

    async def simulate(self, tx_b64: str) -> dict:
        """送らずに試す。返り値の err が None でなければ失敗"""
        opts = {"encoding": "base64", "sigVerify": True, "commitment": "confirmed"}
        return (await self._call("simulateTransaction", [tx_b64, opts])).get("value") or {}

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
    """getTransaction の返事から、ウォレットの残高の前後の差を読む。
    トークンは pre/postTokenBalances (持ち主がウォレットで、そのミントの口座の合計)、ネイティブの SOL は lamports の差に手数料を足し戻す"""
    meta = (info or {}).get("meta") or {}
    if not meta:
        return Fill(None, None, None)
    fee = _int(meta.get("fee"))

    def token_delta(mint: str) -> Optional[int]:
        def total(rows) -> int:
            return sum(
                int((r.get("uiTokenAmount") or {}).get("amount", 0)) for r in rows or [] if r.get("owner") == wallet and r.get("mint") == mint
            )

        if "preTokenBalances" not in meta or "postTokenBalances" not in meta:
            return None
        return total(meta["postTokenBalances"]) - total(meta["preTokenBalances"])

    def native_delta() -> Optional[int]:
        keys = (((info or {}).get("transaction") or {}).get("message") or {}).get("accountKeys") or []
        keys = [k.get("pubkey") if isinstance(k, dict) else k for k in keys]
        pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
        if wallet not in keys or fee is None:
            return None
        i = keys.index(wallet)
        if i >= len(pre) or i >= len(post):
            return None
        # 手数料の分は、スワップで動いた量ではないので足し戻す
        return int(post[i]) - int(pre[i]) + fee

    try:
        bought = native_delta() if buy == NATIVE_SOL else token_delta(buy)
        spent = native_delta() if sell == NATIVE_SOL else token_delta(sell)
    except (TypeError, ValueError):
        bought = spent = None
    return Fill(
        bought_raw=bought if bought is not None and bought > 0 else None,
        sold_raw=-spent if spent is not None and spent < 0 else None,
        fee_lamports=fee,
    )


@dataclass
class SolanaEngine(Engine):
    """Solana の指値 1 つ。外から見た形 (状態・履歴・metrics) は EVM の Engine と同じ。signer が None なら paper"""

    rpc: Optional[SolanaRpc] = None

    async def _quote(self) -> tuple[dict, Look]:
        c = self.cfg
        if self._sell_decimals is None:
            if c.sell_decimals is not None:
                self._sell_decimals = c.sell_decimals
            else:
                probe = await self.api.quote(c.chain, c.sell, c.buy, 10**6)
                self._sell_decimals = int(probe["fromToken"]["decimal"])
        sell_raw = to_raw(c.sell_amount, self._sell_decimals)
        quote = await self.api.quote(c.chain, c.sell, c.buy, sell_raw)
        ft, tt = quote["fromToken"], quote["toToken"]
        if int(ft["decimal"]) != self._sell_decimals:
            # 桁を間違えると売る量が桁違いになる。OKX の返事と合わないなら進まない
            raise ValueError(f"{c.name}: 売るトークンの桁数が合わない (設定 {self._sell_decimals} / OKX {ft['decimal']})")
        bd, quoted_raw = int(tt["decimal"]), int(quote["toTokenAmount"])
        with localcontext() as ctx:
            ctx.prec = 80
            # swap に頼む余裕 (slippage) を引いた受取量の見込み。本当の最低受取量は swap の返事 (tx.minReceiveAmount) で確かめ直す
            est_min = int(Decimal(quoted_raw) * (1 - Decimal(c.slippage_percent) / 100))
        look = Look(
            sell_raw=sell_raw,
            signed_min_raw=max(est_min, 0),
            quoted_raw=quoted_raw,
            need_raw=to_raw(c.min_receive_amount(), bd, round_up=True),
            sell_decimals=self._sell_decimals,
            buy_decimals=bd,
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
        blockhash, last_valid = await self.rpc.latest_blockhash()
        signed = self.signer.sign(tx, blockhash)
        fee = await self.rpc.fee_for_message(message_b64(signed))
        if fee is None or fee > c.max_fee_lamports:
            self.log(f"{c.name}: 指値に届いたが送らない: ネットワーク手数料が上限を超えるか分からない ({fee} lamports / 上限 {c.max_fee_lamports})")
            return
        wire = _b64(bytes(signed))
        sim = await self.rpc.simulate(wire)
        if sim.get("err") is not None:
            if insufficient(sim["err"], sim.get("logs")):
                reason = "残高が足りない (売るトークンか、手数料の SOL)"
                self.store.put(c.name, state=STOPPED_STATE, reason=reason)
                self.log(f"{c.name}: 試し実行で失敗: {reason}。この指値は止めた (直したら reset で戻す)")
            else:
                self.log(f"{c.name}: 指値に届いたが送らない: 試し実行で失敗 ({json.dumps(sim['err'])[:200]})")
            return
        sig = str(signed.signatures[0])
        look = replace(look, signed_min_raw=min_raw)
        fails = int(self.state.get("fails", 0))
        # ここから先で失敗すると、取引が出たかどうか分からない。先に署名 (取引の ID) と期限を書いてから送る
        track = dict(order_uid=sig, last_valid=last_valid, sell_raw=look.sell_raw, min_raw=min_raw, fails=fails)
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
        # 先に高さ、あとで状態を聞く。逆だと「見つからない」と聞いたあとで載った取引を、期限切れと読み違える
        height = await self.rpc.block_height()
        status = await self.rpc.signature_status(sig)
        now = round(self.clock(), 3)
        if status is None:
            if height <= int(st["last_valid"]) + DEAD_MARGIN_BLOCKS:
                self.log(f"{c.name}: 結果待ち (まだ載っていない。期限のブロック {st['last_valid']} / 今 {height})  署名 {sig}")
                return
            self.store.close(c.name, sig, result=R_EXPIRED, closed_at=now)
            self.store.put(c.name, state=WATCH, fails=fails)
            self.log(f"{c.name}: 取引は載らずに期限が切れた。見張りに戻る  署名 {sig}")
            return
        if status.get("confirmationStatus") != "finalized":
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
            if insufficient(status["err"]):
                result, reason = R_INSUFFICIENT, "残高が足りない (売るトークンか、手数料の SOL)"
            elif fails >= MAX_CHAIN_FAILS:
                result, reason = R_FAILED, f"取引が続けて {fails} 回失敗した (失敗でも手数料がかかる)"
            else:
                result, reason = R_FAILED, ""
            self.store.close(c.name, sig, result=result, closed_at=now, fee_lamports=fill.fee_lamports)
            if reason:
                self.store.put(c.name, state=STOPPED_STATE, order_uid=sig, reason=reason)
                self.log(f"{c.name}: 取引が失敗した ({err})。{reason}。この指値は止めた (直したら reset で戻す)  署名 {sig}")
            else:
                self.store.put(c.name, state=WATCH, fails=fails)
                self.log(f"{c.name}: 取引が失敗した ({err})。手数料 {fill.fee_lamports} lamports。見張りに戻る  署名 {sig}")
            return
        # 成功。受け取った量はチェーンの記録から。読めなければ最低受取量 (これ未満では成功しない) を控えめな値として使う
        source = "chain" if fill.bought_raw is not None else "min_receive"
        bought = fill.bought_raw if fill.bought_raw is not None else int(st["min_raw"])
        sold = fill.sold_raw if fill.sold_raw is not None else int(st["sell_raw"])
        self.store.close(c.name, sig, result=R_FILLED, closed_at=now, bought=str(bought), bought_source=source, fee_lamports=fill.fee_lamports)
        self.store.put(
            c.name, state=FILLED_STATE, order_uid=sig, sold=str(sold), bought=str(bought), bought_source=source,
            fee_lamports=fill.fee_lamports, sell_raw=st.get("sell_raw"), min_raw=st.get("min_raw"),
        )
        note = "" if source == "chain" else " (チェーンから読めなかったので最低受取量)"
        self.log(f"{c.name}: 約定  売り {sold} / 受取 {bought}{note} (最小単位)  手数料 {fill.fee_lamports} lamports  署名 {sig}")
