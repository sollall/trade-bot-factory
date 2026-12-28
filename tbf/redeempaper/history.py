"""過去の特定ブロックを公開RPCから採取。通常の replay は保存済みの標本のみ読む。"""
import json
import time
from dataclasses import asdict
from pathlib import Path

from .chain import Block, observe
from .engine import RULES, State, Tick, step

FIXTURE = Path(__file__).with_name("samples.json")
# 過去の調査で先に選んだ急落と償還待ちの定点。機会数・年間収益の推定には使わない。
SAMPLES = [
    ("mETH", [21895543, 21895547, 21897347, 21899147, 21902747]),
    ("Stata", [454003607, 454003616, 454003617, 454003712]),
    ("tBTC", [26458346, 26458350]),
    ("mETH", [26508882, 26508886, 26510686, 26512486, 26516086]),
    ("tBTC", [26560035, 26560039]),
    ("stETH", [26560089, 26560093]),
]


def samples():
    for record in json.loads(FIXTURE.read_text(encoding="utf-8")):
        yield Tick(**record)


def collect():
    states = {name: State() for name in RULES}
    for name, heights in SAMPLES:
        net = "arbitrum" if name == "Stata" else "ethereum"
        urls = ["https://arbitrum-one.public.blastapi.io"] if net == "arbitrum" else None
        for height in heights:
            b = Block(net, height, urls)
            t = next(x for x in observe(b, states) if x.name == name)
            if t.reason.startswith("読取失敗"):
                raise ValueError(f"{height} {t.reason}")
            step(states[name], t)
            yield asdict(t)
            time.sleep(1)


if __name__ == "__main__":
    print(json.dumps(list(collect()), ensure_ascii=False, indent=2))
