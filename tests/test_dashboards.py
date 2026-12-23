"""Grafana のページ分け: 本番 (live) / paper / 検証 (deploy/monitoring/grafana/dashboards/)"""

import json
import re
from pathlib import Path

D = Path(__file__).resolve().parent.parent / "deploy/monitoring/grafana/dashboards"
LIVE, PAPER, RESEARCH = (json.loads((D / f).read_text()) for f in ("trade-bots.json", "trade-bots-paper.json", "trade-bots-research.json"))


def _is_loki(p: dict) -> bool:
    return p.get("datasource", {}).get("type") == "loki"


def _exprs(d: dict) -> list[str]:
    """Prometheus のクエリ (ログのパネルは _log_exprs)"""
    return [t["expr"] for p in d["panels"] if not _is_loki(p) for t in p.get("targets", [])]


def _log_exprs(d: dict) -> list[str]:
    return [t["expr"] for p in d["panels"] if _is_loki(p) for t in p.get("targets", [])]


def _mode(d: dict) -> str:
    (v,) = [t for t in d["templating"]["list"] if t["name"] == "mode"]
    assert v["type"] == "constant"
    return v["query"]


def test_pages_with_distinct_ids_and_links():
    pages = (LIVE, PAPER, RESEARCH, json.loads((D / "services.json").read_text()))
    assert len({d["uid"] for d in pages}) == len({d["title"] for d in pages}) == 4
    for d in pages:
        # ページ同士は、同じタグのダッシュボードへのリンクで行き来する
        assert "trade-bot-factory" in d["tags"] and d["links"][0]["tags"] == ["trade-bot-factory"]
        ids = [p["id"] for p in d["panels"]]
        assert len(ids) == len(set(ids))


def test_live_and_paper_differ_only_in_mode():
    assert (_mode(LIVE), _mode(PAPER)) == ("live", "paper")
    # 片方だけ直して、もう片方を忘れないように。パネルは同じでなければならない
    assert LIVE["panels"] == PAPER["panels"]


def test_live_and_paper_filter_every_series_by_mode():
    for e in _exprs(LIVE):
        if e in ('up{job="okxlimit"}', "okxlimit_configured", "okxlimit_send_enabled"):
            continue  # 道具そのものの状態。mode は無い
        assert 'mode=~"$mode"' in e, e
    # ログも mode の bot のものだけ (本番のページに paper のログを混ぜない)
    assert _log_exprs(LIVE) and all('unit="trade-bot@$mode.service"' in e for e in _log_exprs(LIVE))
    # okxlimit の指値ごとの数字は、どれも mode で絞る (join で済ませない)
    for e in _exprs(LIVE):
        for name, sel in re.findall(r"\b(okxlimit_(?:order|book|submission)_[a-z0-9_]+)(\{[^}]*\})?", e):
            assert 'mode=~"$mode"' in sel, (name, e)


def test_research_page_has_no_mode_and_no_bot_panels():
    assert not any(t["name"] == "mode" for t in RESEARCH["templating"]["list"])
    es = _exprs(RESEARCH)
    assert es and not any("$mode" in e or "tbf_bot" in e for e in es)
    assert any("dexspike_" in e for e in es) and any("wickladder_" in e for e in es)


def test_okxlimit_metrics_used_by_pages_exist():
    src = (D.parents[3] / "tbf/okxlimit/metrics.py").read_text()
    names = {n for d in (LIVE, RESEARCH) for e in _exprs(d) for n in re.findall(r"okxlimit_[a-z0-9_]+", e)}
    assert len(names) > 10 and all(f'"{n}"' in src for n in names), names


def test_summary_includes_bots_before_first_tick():
    (panel,) = [p for p in LIVE["panels"] if p["title"] == "全 bot サマリー"]
    assert panel["type"] == "table"
    assert all(t["instant"] and "$bot" not in t["expr"] for t in panel["targets"])
    assert "tbf_bot_errors_1h" in panel["targets"][0]["expr"]
    assert panel["transformations"][0]["id"] == "merge"
    columns = panel["transformations"][1]["options"]["renameByName"]
    assert set(columns) == {"Value #" + t["refId"] for t in panel["targets"]}
    assert panel["gridPos"]["y"] + panel["gridPos"]["h"] <= min(
        p["gridPos"]["y"] for p in LIVE["panels"] if p["type"] == "timeseries"
    )


def test_service_summary_discovers_workers_and_services():
    page = json.loads((D / "services.json").read_text())
    expr = _exprs(page)[0]
    assert 'up{service!=""}' in expr
    assert 'up{job=~"trade-bot-(paper|live)"}' in expr


def test_monpump_page_uses_metrics_that_exist(tmp_path):
    from tbf.monpump import __main__ as app
    from tbf.monpump.strategy import enter, initial

    page = json.loads((D / "monpump.json").read_text())
    assert page["uid"] == "trade-bot-factory-monpump"
    assert "trade-bot-factory" in page["tags"] and page["links"][0]["tags"] == ["trade-bot-factory"]
    ids = [p["id"] for p in page["panels"]]
    assert len(ids) == len(set(ids))
    book = initial(1000)
    enter(book, "A", 0, 1, 1, 100)
    book["poll"] = {"time": 1, "waiting": ["B"], "tags": {"B": 0}, "errors": ["scan:B"]}
    app.save(tmp_path / "paper.json", book)
    text = app.render_metrics(tmp_path / "paper.json", [])
    names = {n for e in _exprs(page) for n in re.findall(r"\b(?:monpump|tbf_bot)_[a-z0-9_]+", e)}
    assert len(names) > 15 and all(f"\n{n}{{" in text or f"\n{n} " in text for n in names), names
    assert all('unit="monpump-paper.service"' in e for e in _log_exprs(page))
