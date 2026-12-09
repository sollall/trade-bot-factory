"""python -m tbf.dexspike と同じ (使い方は --help)。前からの呼び方を残しておくための入口"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tbf.dexspike.__main__ import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
