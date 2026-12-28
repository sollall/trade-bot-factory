"""発行元で交換できる価値 (トークン 1 枚が ETH / BTC いくつ分か)。Ethereum のコントラクトの比率を読む。

実際にいつでも交換できるという意味ではない (待ち時間・上限・原資の不足がある)。市場の値段がこれより長く安いままの
トークンを避けるために使う。
"""

from __future__ import annotations

from typing import Optional

from tbf.lstdip.chain import Chain, Route, RpcError
from tbf.onchain.abi import decode_words, encode_call

# 利回りが付かず、1 枚 = 1 ETH / 1 BTC として扱うもの
PAR = {"ETH", "WETH", "STETH", "FRXETH", "WBTC", "CBBTC", "TBTC", "SOLVBTC"}
RATES = {
    "WSTETH": ("0x7f39c581f595b53c5cb19bd0b3f8da6c935e2ca0", "stEthPerToken()"),
    "RETH": ("0xae78736cd615f374d3085123a210448e74fc6393", "getExchangeRate()"),
    "CBETH": ("0xbe9895146f7af43049ca1c1ae358b0541ea49704", "exchangeRate()"),
    "WEETH": ("0xcd5fe23c85820f7b72d0926fc9b05b43e359b7ee", "getRate()"),
    "METH": ("0xe3cbd06d7dadb3f4e6557bab7edd924cd1489e8f", "mETHToETH(uint256)"),
    "RSETH": ("0x349a73444b1a310bae67ef67973022020d70020d", "rsETHPrice()"),
    "EZETH": ("0x387dbc0fb00b26fb085aa658527d5be98302c84c", "getRate()"),
    "OSETH": ("0x2a261e60fb14586b474c208b1b7ac6d0f5000306", "convertToAssets(uint256)"),
    "ETHX": ("0xcf5ea1b38380f6af39068375516daf40ed70d299", "getExchangeRate()"),
    "PUFETH": ("0xd9a442856c234a39a81a089c06451ebaa4306a72", "convertToAssets(uint256)"),
    "LBTC": ("0x8236a87084f8b84306f72007f36f2618a5634494", "getRate()"),
}
E18 = 10**18


def read_rates(chain: Chain, block: Optional[int] = None) -> dict[str, float]:
    """Ethereum から比率をまとめて読む。読めなかったものは入れない (入っていないトークンは買わない)"""
    calls = [(to, encode_call(fn, *((["uint256"], [E18]) if "(uint256)" in fn else ([], [])))) for to, fn in RATES.values()]
    out = {}
    for sym, (ok, data) in zip(RATES, chain.call_many(calls, block)):
        try:
            v = decode_words(data)[0] / E18 if ok else 0.0
        except (ValueError, IndexError) as err:
            raise RpcError(f"{chain.name}: 交換比率が読めない ({err})") from err
        if 0.5 < v < 5:  # 桁や関数が変わったときに、おかしな値で買わない
            out[sym] = v
    return out


def value(sym: str, rates: dict[str, float]) -> Optional[float]:
    return 1.0 if sym.upper() in PAR else rates.get(sym.upper())


def fair_price(r: Route, rates: dict[str, float]) -> Optional[float]:
    """asset 1 枚が quote いくつ分か"""
    a, q = value(r.asset, rates), value(r.quote, rates)
    return a / q if a and q else None
