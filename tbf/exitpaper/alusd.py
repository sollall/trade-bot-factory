"""Compare quotes for the same historical alUSD inventory. No fills or P&L."""
from decimal import Decimal, ROUND_CEILING, localcontext

from tbf.redeempaper.chain import call

# ID217, Ethereum transaction 0x08c5333dae3b8e1e2fa78bbecda72b75ce0e473a5dabefabdfd998536c5225a7
LEGS = (453006731291371100641, 2718042128590055835845,
        4530071954126813511479, 679512095515034437184)
TOTAL = sum(LEGS)
A = "0x1edd809bc939dc80630cd9f7aea2247a83440fe5"
B = "0x460638e6f7605b866736e38045c0de8294d7d87f"
C = "0x17f9682c9cd1a448b31c0428f1d0783ed13a9fa3"
D = "0x43b4fdfd4ff969587185cdb6f0bd875c5fc83f8c"
USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
USDT = "0xdac17f958d2ee523a2206206994597c13d831ec7"
DOLA = "0x865377367054516e17014ccded1e7d814edc9ce4"
SHARE_B = "0xb45ad160634c528cc3d2926d9807104fa3157305"
SHARE_C = "0xcacd6fd266af91b8aed52accc382b4e165586e29"
VAULT_B = "0xe5f24791e273cb96a1f8e5b67bc2397f0ad9b8b4"
VAULT_C = "0x4f95c5ba0c7c69fb2f9340e190ccee890b3bd87c"
THREE = "0xbebc44782c7db0a1a60cb6fe97d0b483032ff1c7"
V3 = "0x8751b7494b206c73a49ba034225ef36466569545"
V4 = "0x000000000004444c5dc75cb358380d2e3de08a90"
V4_QUOTER = "0x99bd42b2b22e531f283b7f8a86dff631eb16a9d1"
HOOK = "0x0000113dcf4add69999fad8f20f2b63f979bfcc0"
BACKING = [(USDC, A), (SHARE_B, B), (SHARE_C, C), (USDT, THREE), (DOLA, VAULT_B),
           (USDC, V3), (USDC, VAULT_C), (USDC, V4), (USDC, THREE)]


def dy(pool, qty, j=1):
    method = "get_dy_underlying" if pool == D else "get_dy"
    i, j = (1, 0) if pool == B else (0, j)
    return call(pool, method + "(int128,int128,uint256)", i, j, qty)


def v4_quote(amount):
    # One dynamic tuple with a static PoolKey, oneForZero, and empty hookData.
    return call(V4_QUOTER, "quoteExactInputSingle(((address,address,uint24,int24,address),bool,uint128,bytes))",
                32, USDC, USDT, 0x800000, 1, HOOK, 0, amount, 8 * 32, 0)


def compare(ts, gas_wei, legs, halves):
    # All USDC figures in micro-USDC. Same assumptions as the ID217 replay.
    if min(*legs, *halves, gas_wei) <= 0 or ts < 1798126283:
        raise ValueError("invalid quote")
    principal = 13_518_622_164
    carry = principal * (ts - 1798126283) // (20 * 365 * 86400)
    # Prior breakeven + $5 reserve, replacing the original sale gas.
    basis = 7_947_799_457 - 1_769_017 + carry
    gas4, gas2 = (units * gas_wei * 2000 // 10**12 for units in (1_216_787, 550_000))
    floor = basis + (principal + 199) // 200
    return dict(legs=legs, halves=halves, four=sum(legs), two=sum(halves),
                gas4=gas4, gas2=gas2, gas_wei=gas_wei, carry=carry, basis=basis,
                advantage=sum(legs) - gas4 - sum(halves) + gas2,
                pass4=sum(legs) >= floor + gas4, pass2=sum(halves) >= floor + gas2)


def dola_out(amount, slot, liquidity, fee):
    # DOLA is token0. Limit the estimate to the current tick (no extrapolation).
    p, tick = slot[:2]
    if tick >= 2**255:
        tick -= 2**256
    if not -887272 <= tick <= 887272 or min(p, liquidity, amount) <= 0 or fee != 100:
        raise ValueError("unexpected DOLA pool")
    scaled = liquidity << 96
    net = amount * (1_000_000 - fee) // 1_000_000
    denom = scaled + net * p
    end = (scaled * p + denom - 1) // denom
    with localcontext() as ctx:
        ctx.prec = 80
        bound = Decimal("1.0001") ** (Decimal(tick) / 2) * (1 << 96)
        if end <= bound.to_integral_value(rounding=ROUND_CEILING):
            raise ValueError("DOLA tick boundary reached")
    return liquidity * (p - end) // (1 << 96)


def quote(block):
    a, b, c, d = LEGS
    reads = dict(a=dy(A, a), b=dy(B, b), c=dy(C, c), d=dy(D, d, 3),
                 half_a=dy(A, TOTAL // 2), half_d=dy(D, TOTAL - TOTAL // 2, 2),
                 asset_b=call(SHARE_B, "asset()"), asset_c=call(VAULT_C, "asset()"))
    for k, (token, holder) in enumerate(BACKING):
        reads[k] = call(token, "balanceOf(address)", holder)
    reads.update(fee=call(V3, "fee()"), slot=call(V3, "slot0()"),
                 liquidity=call(V3, "liquidity()"), token0=call(V3, "token0()"),
                 token1=call(V3, "token1()"))
    raw = block.batch(reads)
    q = {k: v[0] for k, v in raw.items()}
    if (q["token0"], q["token1"]) != (int(DOLA, 16), int(USDC, 16)):
        raise ValueError("unexpected DOLA pool tokens")
    if (q["asset_b"], q["asset_c"]) != (int(DOLA, 16), int(USDC, 16)):
        raise ValueError("unexpected vault assets")
    r = block.batch(dict(dola=call(SHARE_B, "previewRedeem(uint256)", q["b"]),
                         usdc=call(VAULT_C, "previewRedeem(uint256)", q["c"]),
                         v4=v4_quote(q["d"])))
    dola, usdc, out_d = r["dola"][0], r["usdc"][0], r["v4"][0]
    out_b = dola_out(dola, raw["slot"], q["liquidity"], q["fee"])
    needed = [max(q["a"], q["half_a"]), q["b"], q["c"], q["d"], dola,
              out_b, usdc, out_d, q["half_d"]]
    if any(q[i] < n or n <= 0 for i, n in enumerate(needed)):
        raise ValueError("insufficient observed backing")
    fee = block.rpc._post(block.rpc.rpcs, "eth_feeHistory", ["0x1", hex(block.height), [50]])
    if int(fee["oldestBlock"], 16) != block.height or int(fee["baseFeePerGas"][0], 16) != block.fee:
        raise ValueError("fee block mismatch")
    gas = block.fee + int(fee["reward"][0][0], 16)
    return compare(block.ts, gas, [q["a"], out_b, usdc, out_d], [q["half_a"], q["half_d"]])
