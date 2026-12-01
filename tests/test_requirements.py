"""サーバーは requirements.txt から依存を入れる (deploy/setup-bot-server.sh)。uv.lock とずれていたら落とす"""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def test_requirements_txt_matches_uv_lock():
    uv = shutil.which("uv")
    if not uv:
        pytest.skip("uv が無い")
    out = subprocess.run(
        [uv, "export", "--frozen", "--no-dev", "--no-header", "--format", "requirements-txt"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout
    assert out == (ROOT / "requirements.txt").read_text(), (
        "requirements.txt が uv.lock と合っていません: "
        "uv export --frozen --no-dev --no-header --format requirements-txt -o requirements.txt"
    )
