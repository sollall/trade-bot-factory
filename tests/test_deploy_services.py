"""常駐の道具 (deploy/services/*.service) の決まりごと。deploy/setup-bot-server.sh が、置いてある unit を全部入れて
起動し、Prometheus の見張り先を作る (docs/vps.md の「常駐の道具」)。ここが崩れると、サーバーでだけ気づくことになる"""

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SERVICES = ROOT / "deploy" / "services"
UNITS = sorted(SERVICES.glob("*.service"))
# bot (paper / live)・Prometheus・Grafana が使っている番号
RESERVED_PORTS = {8787, 8788, 9090, 3000}


def header(unit: Path, key: str) -> str:
    m = re.search(rf"^# {key}:[ \t]*(.*)$", unit.read_text(), re.M)
    return m.group(1).strip() if m else ""


def test_there_are_services():
    assert any(u.stem == "okxlimit" for u in UNITS)


@pytest.mark.parametrize("unit", UNITS, ids=lambda u: u.stem)
def test_unit_follows_the_rules(unit):
    text = unit.read_text()
    assert re.fullmatch(r"[a-z][a-z0-9-]*", unit.stem)
    assert not unit.stem.startswith("trade-bot")  # bot 本体の unit と紛れない名前にする
    assert "User=tradebot" in text and "NoNewPrivileges=true" in text
    port = header(unit, "tbf-metrics-port")
    assert port, "サービス一覧に必要な tbf-metrics-port がありません"
    assert port.isdigit() and int(port) not in RESERVED_PORTS
    # 鍵のファイルを読む unit には、ひな形 (deploy/services/<名前>.env) が要る。無いと新しいサーバーで起動できない
    for env in re.findall(r"^EnvironmentFile=-?(\S+)$", text, re.M):
        assert env == f"/etc/trade-bot/{unit.stem}.env"
        template = SERVICES / f"{unit.stem}.env"
        assert template.exists()
        # ひな形に値を書かない (鍵はサーバーの上でだけ書く)
        assert all(line.startswith("#") or not line.strip() for line in template.read_text().splitlines())


def test_metrics_ports_do_not_collide():
    ports = [p for p in (header(u, "tbf-metrics-port") for u in UNITS) if p]
    assert len(ports) == len(set(ports))


@pytest.mark.parametrize("unit", UNITS, ids=lambda u: u.stem)
def test_precheck_passes_without_keys(unit):
    """入れ替える前のチェックは、鍵も通信も無しで通ること (サーバーでは tradebot が鍵のファイル無しで動かす)"""
    args = header(unit, "tbf-precheck")
    if not args:
        pytest.skip("チェック無し")
    argv = [a.replace("/opt/trade-bot-factory", str(ROOT)) for a in args.split()]
    env = {"PATH": "/usr/bin:/bin"}
    subprocess.run([sys.executable, *argv], cwd=ROOT, env=env, check=True, capture_output=True, timeout=60)


def test_prometheus_reads_what_setup_writes():
    prom = (ROOT / "deploy/monitoring/prometheus/prometheus.vps.yml").read_text()
    setup = (ROOT / "deploy/setup-bot-server.sh").read_text()
    for path in ("targets/trade-bot-paper.json", "targets/trade-bot-live.json", "targets/services/*.json"):
        assert f"/etc/prometheus/{path}" in prom
    assert '$TARGETS/trade-bot-$m.json' in setup and '$TARGETS/services/$name.json' in setup
    assert "prometheus/targets/" in (ROOT / "deploy/monitoring/.gitignore").read_text()


def test_old_unit_path_still_resolves():
    """この仕組みが入る前の setup-bot-server.sh は deploy/okxlimit.service を入れようとする。
    無いとその回の更新が途中で失敗するので、リンクを残してある"""
    assert (ROOT / "deploy/okxlimit.service").resolve() == (SERVICES / "okxlimit.service").resolve()


@pytest.mark.parametrize("script", ["deploy/setup-bot-server.sh", "deploy/auto-update.sh"])
def test_shell_syntax(script):
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("bash が無い")
    subprocess.run([bash, "-n", str(ROOT / script)], check=True)
