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
    assert any(u.stem == "pdxgap" for u in UNITS)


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


@pytest.mark.parametrize("chain", ["ethereum", "arbitrum", "base"])
def test_lstdip_bots_are_separate_and_never_run_with_the_old_one(chain):
    name = f"lstdip-{chain}"
    text = (SERVICES / f"{name}.service").read_text()
    port = header(SERVICES / f"{name}.service", "tbf-metrics-port")
    lines = text.splitlines()
    for line in (
        f"ExecStart=/opt/trade-bot-venv/bin/python -m tbf.lstdip run --chain {chain}",
        f"StateDirectory=trade-bot-{name}",
        f"Environment=LSTDIP_DB=/var/lib/trade-bot-{name}/lstdip.sqlite",
        f"Environment=LSTDIP_CONFIG=/var/lib/trade-bot-{name}/lstdip.toml",
        f"ExecStartPre=/bin/cp -n /opt/trade-bot-factory/lstdip.toml /var/lib/trade-bot-{name}/lstdip.toml",
        f"Environment=LSTDIP_METRICS_PORT={port}",
        "Environment=LSTDIP_ADOPT=/var/lib/trade-bot-lstdip/lstdip.sqlite",
        "Conflicts=lstdip.service",  # 前の 1 つの lstdip が止まってから
        "After=network-online.target lstdip.service",
    ):
        assert line in lines, line
    # 前の名前の鍵のファイルと SERVICES_OFF を引き継ぐ
    assert header(SERVICES / f"{name}.service", "tbf-replaces") == "lstdip"
    assert not (SERVICES / "lstdip.service").exists()


def _setup_services(tmp_path, off=""):
    """setup-bot-server.sh の道具の部分だけを、手元のフォルダと偽の systemctl で動かす"""
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("bash が無い")
    text = (ROOT / "deploy/setup-bot-server.sh").read_text()
    part = text[text.index('MON="$APP_DIR/deploy/monitoring"'):text.index("# ---- 監視 (Prometheus / Grafana")]
    app, etc, units = tmp_path / "app", tmp_path / "etc", tmp_path / "units"
    if not app.exists():
        shutil.copytree(SERVICES, app / "deploy/services")
    etc.mkdir(exist_ok=True)
    units.mkdir(exist_ok=True)
    part = part.replace("/etc/trade-bot", str(etc)).replace("/etc/systemd/system", str(units))
    head = f"""set -euo pipefail
APP_DIR={app}; NEW=0123456789abcdef; SERVICES_OFF="{off}"
systemctl() {{ echo "systemctl $*"; }}
chown() {{ :; }}; sleep() {{ :; }}; as_bot() {{ :; }}
"""
    return subprocess.run([bash, "-c", head + part], check=True, capture_output=True, text=True).stdout


def test_setup_moves_from_one_lstdip_to_three(tmp_path):
    (tmp_path / "etc").mkdir()
    (tmp_path / "units").mkdir()
    (tmp_path / "etc/lstdip.env").write_text("WEBHOOK_URL=x\n")
    (tmp_path / "etc/services").write_text(" lstdip pdxgap\n")
    (tmp_path / "units/lstdip.service").write_text("old")
    out = _setup_services(tmp_path)
    for c in ("ethereum", "arbitrum", "base"):
        env = tmp_path / f"etc/lstdip-{c}.env"
        assert env.read_text() == "WEBHOOK_URL=x\n" and env.stat().st_mode & 0o777 == 0o600
        assert f"systemctl restart lstdip-{c}\n" in out
    assert "systemctl disable --now lstdip\n" in out and not (tmp_path / "units/lstdip.service").exists()
    # 前の名前の無い道具は、ひな形のまま
    assert (tmp_path / "etc/pdxgap.env").read_text() == (SERVICES / "pdxgap.env").read_text()
    # 次の更新で、サーバーで書き換えた鍵のファイルを上書きしない
    (tmp_path / "etc/lstdip-base.env").write_text("WEBHOOK_URL=y\n")
    _setup_services(tmp_path)
    assert (tmp_path / "etc/lstdip-base.env").read_text() == "WEBHOOK_URL=y\n"


@pytest.mark.parametrize("off,started", [("lstdip", set()), ("lstdip-base", {"ethereum", "arbitrum"})])
def test_setup_keeps_off_what_was_off(tmp_path, off, started):
    out = _setup_services(tmp_path, off)
    assert {c for c in ("ethereum", "arbitrum", "base") if f"systemctl restart lstdip-{c}\n" in out} == started


def test_prometheus_reads_what_setup_writes():
    prom = (ROOT / "deploy/monitoring/prometheus/prometheus.vps.yml").read_text()
    setup = (ROOT / "deploy/setup-bot-server.sh").read_text()
    for path in ("targets/trade-bot-paper.json", "targets/trade-bot-live.json", "targets/services/*.json"):
        assert f"/etc/prometheus/{path}" in prom
    assert '$TARGETS/trade-bot-$m.json' in setup and '$TARGETS/services/$name.json' in setup
    assert "prometheus/targets/" in (ROOT / "deploy/monitoring/.gitignore").read_text()


@pytest.mark.parametrize("script", ["deploy/setup-bot-server.sh", "deploy/auto-update.sh"])
def test_shell_syntax(script):
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("bash が無い")
    subprocess.run([bash, "-n", str(ROOT / script)], check=True)
