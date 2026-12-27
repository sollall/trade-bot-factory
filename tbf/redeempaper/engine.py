"""売買の判定は公開データから切り離し、過去の再生にも同じものを使う。"""
from dataclasses import asdict, dataclass, field

UNIT = 10**18  # 原資も受取額も 1 ETH / 1 BTC を 10^18 とする
SAT = 10**10
DAY = 86400


@dataclass(frozen=True)
class Rule:
    size: int
    wait: int          # 入口の資金費用の見込み、秒
    discount_bp: int   # 購入価格の償還価値に対する割引
    extra_bp: int      # ガス・契約上の控除とは別の費用枠
    minimum_bp: int    # 元本に対して必要な費用後の余裕
    delay: int = 48


RULES = {
    "mETH": Rule(8 * UNIT, DAY, 200, 50, 50),
    "weETH": Rule(5 * UNIT, 10 * DAY, 100, 50, 0),
    "tBTC": Rule(125_000_000 * SAT, DAY, 200, 50, 50),
    "Stata": Rule(UNIT, 0, 20, 10, 5, delay=2),
    "stETH": Rule(8 * UNIT, 7 * DAY, 200, 50, 50),
}


@dataclass
class Tick:
    name: str
    block: int
    ts: int
    tokens: int = 0   # 全量購入の受取枚数
    payout: int = 0   # 償還時の契約上の控除後
    gas: int = 0      # 原資換算
    data: dict = field(default_factory=dict)
    reason: str = ""
    block_hash: str = ""

    @property
    def rule(self):
        return RULES[self.name]

    def net(self, age=None, payout=None):
        r = self.rule
        seconds = r.wait if age is None else age
        carry = r.size * 4 * seconds // (365 * DAY * 100)
        return (self.payout if payout is None else payout) - r.size - self.gas - r.size * r.extra_bp // 10000 - carry

    def skip(self, *, check_capacity=True):
        if self.reason:
            return self.reason
        r = self.rule
        if min(self.tokens, self.payout, self.gas) <= 0:
            return "見積もり不備"
        # weETH study uses 5.05 ETH per 5 WETH, not 1% of the redemption amount.
        denominator = r.size if self.name == "weETH" else self.payout
        if (self.payout - r.size) * 10000 < denominator * r.discount_bp:
            return "割引不足"
        if self.net() * 10000 < r.size * r.minimum_bp:
            return "費用後の余裕不足"
        if check_capacity and self.name == "tBTC":
            if self.data.get("free_sat", 0) < self.data["request_sat"]:
                return "BTC原資未確認・不足"
        if self.name == "Stata":
            if self.data["max_shares"] < self.tokens or self.data["available"] < self.payout:
                return "即時償還枠不足"
        return ""


@dataclass
class State:
    block: int = 0
    ts: int = 0
    signal: int = 0
    position: dict | None = None
    rearm: bool = False
    reviewed: bool = False
    cursor: int = 0   # tBTC 完了ログを確認済みのブロック
    signal_block: int = 0


def settlement(buy: Tick, now: Tick):
    """受取の代理指標が揃うまで資金を拘束する。入口の価格に戻る必要はない。"""
    q, d = buy.data, now.data
    if now.reason:
        return None
    if buy.name == "mETH":
        if (d["funded"] >= q["requested"] + buy.payout
                and d["final"] >= buy.block + d["lag"]):
            return buy.payout
    elif buy.name == "weETH":
        # Queue progress is a proxy. No real NFT is created by the paper account.
        if (d["final"] >= q["next"] and d["next"] > q["next"]
                and d.get("frozen", 0) > 0 and d.get("valid") == 1):
            return min(buy.payout, buy.tokens * d["frozen"] // UNIT)
    elif buy.name == "stETH":
        if d["final"] > q["last"]:
            return min(buy.payout, d["share_value"])
    elif buy.name == "tBTC":
        if (d.get("completed_wallet") == q["wallet"]
                and buy.block < d["completion_block"] <= now.block):
            return buy.payout
    return None


def step(state: State, tick: Tick) -> tuple[str, str, int | None]:
    """1ルート1口。戻り値はイベント、説明、決済した分だけの試算損益。"""
    if tick.block <= state.block or tick.ts < state.ts:
        return "IGNORE", "重複・逆行", None
    state.block, state.ts = tick.block, tick.ts
    if state.position:
        buy = Tick(**state.position)
        age = tick.ts - buy.ts
        if tick.name == "tBTC" and not tick.reason:
            state.cursor = tick.data["scanned"]
            if age >= buy.data["timeout"]:
                state.reviewed = True
        amount = settlement(buy, tick)
        if amount is not None and not (tick.name == "tBTC" and state.reviewed):
            state.position = None
            state.rearm = True
            state.reviewed = False
            return "CLOSE", f"償還推定 {age/3600:.2f}h", buy.net(age, amount)
        if age > 2 * buy.rule.wait or state.reviewed:
            return "REVIEW", tick.reason or "長期未決済・資金拘束中", None
        return "WAIT", tick.reason or "償還待ち", None

    reason = tick.skip()
    if state.rearm:
        if reason == "割引不足":
            state.rearm = False
        return "SKIP", reason or "同じ割引の再計上を防止", None
    if reason:
        action = "CANCEL" if state.signal else "SKIP"
        state.signal = 0
        return action, reason, None
    expiry = 10 if tick.name == "Stata" else 120
    missed = tick.name == "weETH" and tick.block > state.signal_block + 4
    if not state.signal or tick.ts - state.signal > expiry or missed:
        state.signal = tick.ts
        state.signal_block = tick.block
        return "SIGNAL", "再見積もり待ち", None
    if tick.name == "weETH" and tick.block < state.signal_block + 4:
        return "PENDING", "4ブロック後に再確認", None
    if tick.ts - state.signal < tick.rule.delay:
        return "PENDING", "再見積もり待ち", None
    state.signal = 0
    if tick.name == "Stata":
        state.rearm = True
        return "ATOMIC", "同一ブロックの即時償還試算", tick.net()
    state.position = asdict(tick)
    state.cursor = tick.block
    return "OPEN", "仮想購入・償還申請", None
