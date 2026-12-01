"""bots/<id>/bot.py を探して Bot を集める"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

from tbf.core.bot import Bot

ROOT = Path(__file__).resolve().parent.parent
BOTS_DIR = ROOT / "bots"


def bot_ids(bots_dir: Path = BOTS_DIR) -> list[str]:
    return sorted(
        d.name for d in bots_dir.iterdir() if d.is_dir() and not d.name.startswith("_") and (d / "bot.py").exists()
    )


def load_bot(bot_id: str) -> Bot:
    mod = importlib.import_module(f"bots.{bot_id}.bot")
    bot = getattr(mod, "bot", None)
    if not isinstance(bot, Bot):
        raise TypeError(f"bots/{bot_id}/bot.py: `bot = Bot(...)` を定義してください")
    if bot.id != bot_id:
        raise ValueError(f'bots/{bot_id}: id "{bot.id}" はディレクトリ名と一致させてください')
    return bot


def load_all(bots_dir: Path = BOTS_DIR) -> list[Bot]:
    return [load_bot(i) for i in bot_ids(bots_dir)]


def _is_bots_module(name: str) -> bool:
    return name == "bots" or name.startswith("bots.")


def reload_all(bots_dir: Path = BOTS_DIR) -> list[Bot]:
    """bots/ を読み直す (VPS のリロード用)。全部通るか、何も変えないか:
    1 つでも読めなければ sys.modules を元に戻して例外を上げる。
    読み直すのは bots パッケージだけ。tbf/ の変更は拾わない (そちらは再起動が要る)"""
    old = {n: m for n, m in sys.modules.items() if _is_bots_module(n)}
    for n in old:
        del sys.modules[n]
    importlib.invalidate_caches()
    try:
        return load_all(bots_dir)
    except BaseException:
        for n in [n for n in sys.modules if _is_bots_module(n)]:
            del sys.modules[n]
        sys.modules.update(old)
        raise
