"""python scripts/new_bot.py <id> [--fast] : テンプレートから bot を作る (--fast は N 秒ごとに動く高頻度 bot)"""

import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

args = [a for a in sys.argv[1:] if a != "--fast"]
fast = len(args) != len(sys.argv) - 1
if len(args) != 1 or not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", args[0]):
    sys.exit("usage: python scripts/new_bot.py <id> [--fast]   (a-z, 0-9, _ / 先頭は英字)")
bot_id = args[0]
dest = ROOT / "bots" / bot_id
if dest.exists():
    sys.exit(f"bots/{bot_id} already exists")
shutil.copytree(ROOT / "bots" / ("_template_fast" if fast else "_template"), dest, ignore=shutil.ignore_patterns("__pycache__"))
f = dest / "bot.py"
f.write_text(f.read_text().replace("__BOT_ID__", bot_id))
print(f"created bots/{bot_id}/bot.py")
