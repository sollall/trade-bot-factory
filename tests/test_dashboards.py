"""Grafana のページ: 一覧 (比較) → bot 個別 / 道具ごと (deploy/monitoring/grafana/dashboards/)"""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
D = ROOT / "deploy/monitoring/grafana/dashboards"
PAGES = {f.stem: json.loads(f.read_text()) for f in D.glob("*.json")}
OVERVIEW, BOT, GAP = (PAGES[n] for n in ("overview", "bot", "gap"))
DISTANCE = 'gap_paper_order_distance_bps{mode="paper",bot="$bot"}'


def _panels(d: dict) -> list[dict]:
    """畳んだ行 (row) の中のパネルも含める"""
    return [q for p in d["panels"] for q in (p, *p.get("panels", []))]


def _is_loki(p: dict) -> bool:
    return p.get("datasource", {}).get("type") == "loki"


def _exprs(d: dict) -> list[str]:
    """Prometheus のクエリ (ログのパネルは _log_exprs)"""
    return [t["expr"] for p in _panels(d) if not _is_loki(p) for t in p.get("targets", [])]


def _log_exprs(d: dict) -> list[str]:
    return [t["expr"] for p in _panels(d) if _is_loki(p) for t in p.get("targets", [])]


def _panel(d: dict, title: str) -> dict:
    (p,) = [p for p in _panels(d) if p.get("title", "").startswith(title)]
    return p


INDIVIDUAL = {  # 個別ページと、上部で見る bot の絞り方
    "bot": 'mode="$mode", bot="$bot"',
    "monpump": 'mode="paper", bot="monpump"',
    "gap": 'mode="paper",bot="$bot"',
    "pdxgap": 'mode="paper",bot="pdxgap"',
    "lstdip": 'mode="paper", bot="$bot"',
    "alt_pump_follow": 'mode="$mode", bot="alt_pump_follow"',
}
# 共通の仕組みで動く bot のうち、専用ページがあるもの。その bot だけの数字 (下部に置くもの) ができたら作る。
# 無い間は Bot 個別で切り替えて見る (中身が同じページを増やすと、ページの一覧が混む)
OWN_PAGE = ("alt_pump_follow",)
PAPER_TOOLS = {"alusd-paper", "redeem-paper", "rotation-paper"}


def _top(d: dict) -> list[dict]:
    """個別ページの上部 (どの bot にもある共通の数字)。区切りの段より上"""
    i = next(i for i, p in enumerate(d["panels"]) if p["type"] == "row" and p["title"].startswith("ここから下は"))
    return d["panels"][:i]


def _own(d: dict) -> list[dict]:
    """個別ページの下部 (そのページだけの数字)。区切りの段より下"""
    return d["panels"][len(_top(d)) + 1:]


def test_individual_pages_share_the_same_top():
    # 個別ページは、上が全部の bot に共通の数字 (同じ並び・同じ見た目)、下がそのページだけの数字
    assert set(INDIVIDUAL) == set(PAGES) - {"overview", "services"} - PAPER_TOOLS
    want = json.dumps(_top(BOT), ensure_ascii=False, sort_keys=True)
    titles = [p["title"] for p in _top(BOT)]
    assert titles[:9] == ["状態", "資産", "累計", "24 時間", "7 日", "30 日", "DD (今)", "最大 DD (30 日)", "エラー (1 時間)"]
    assert titles[9:] == ["資産", "ドローダウン", "持ち高 (枚。マイナスは売り)", "いまの持ち高"]
    for name, select in INDIVIDUAL.items():
        top = _top(PAGES[name])
        same = json.dumps(top, ensure_ascii=False, sort_keys=True).replace(json.dumps(select)[1:-1], json.dumps(INDIVIDUAL["bot"])[1:-1])
        assert same == want, name
        # 上部は共通メトリクスを使い、その bot だけに絞る。保有の表だけは、あれば両脚の内訳を優先する。
        for p in top:
            assert p["gridPos"]["y"] + p["gridPos"]["h"] <= 19
            for t in p["targets"]:
                metrics = set(re.findall(r"\b[a-z]+_[a-z0-9_]+(?={)", t["expr"]))
                if p["title"] == "いまの持ち高":
                    assert metrics == {"gap_paper_position_qty", "tbf_bot_position_qty"}
                    assert t["expr"].count(select) == 2
                else:
                    assert select in t["expr"] and metrics <= COMMON, t["expr"]
        row = PAGES[name]["panels"][len(top)]
        assert row["gridPos"] == {"x": 0, "y": 19, "w": 24, "h": 1} and not row["collapsed"]
        own = _own(PAGES[name])
        assert own and all(p["gridPos"]["y"] >= 20 for p in own)
        # 下部で上部と同じ数字を繰り返さない (題が同じパネルを置かない)
        assert not {p["title"] for p in own} & set(titles), name
    for d in ("7d", "30d"):
        assert any(f"offset {d})" in t["expr"] and "tbf_bot_capital_usd" in t["expr"] for p in _top(BOT) for t in p["targets"])


def test_common_numbers_come_from_every_kind_of_bot():
    # 上部で使う数字は、共通の仕組みの bot も、常駐の道具 (monpump・価格差 bot・lstdip) も出している
    sources = {
        "worker": (ROOT / "tbf/worker/ops.py").read_text(),
        "gap": (ROOT / "tbf/pdxgap/metrics.py").read_text(),
        "lstdip": "".join(f.read_text() for f in (ROOT / "tbf/lstdip").glob("*.py")),
    }
    for name in COMMON:
        assert all(f'"{name}"' in src for src in sources.values()), name
    monpump = (ROOT / "tbf/monpump/__main__.py").read_text()
    assert '"tbf_bot_" + name' in monpump
    assert all(f'gauge("{n.removeprefix("tbf_bot_")}"' in monpump or f'"{n}"' in monpump for n in COMMON), COMMON


COMMON = {
    "tbf_bot_running", "tbf_bot_equity_usd", "tbf_bot_peak_equity_usd", "tbf_bot_capital_usd", "tbf_bot_return_ratio",
    "tbf_bot_drawdown_ratio", "tbf_bot_errors_1h", "tbf_bot_position_qty",
}


def test_every_page_can_reach_every_page():
    # ページが増えたので、右上は「一覧」「ページを選ぶ」(全ページのプルダウン)「監視の状態」の 3 つ
    uids = {d["uid"] for d in PAGES.values()}
    assert len(uids) == len({d["title"] for d in PAGES.values()}) == len(PAGES)
    for d in PAGES.values():
        assert d["tags"] == ["trade-bot-factory"]
        home, pick, health = d["links"]
        assert (home["url"], health["url"]) == ("/d/trade-bot-factory", "/d/trade-bot-services")
        assert pick["type"] == "dashboards" and pick["asDropdown"] and pick["tags"] == d["tags"] and pick["keepTime"]
        ids = [p["id"] for p in _panels(d)]
        assert len(ids) == len(set(ids))


def test_bots_with_their_own_strategy_get_their_own_page():
    # 同じ戦略で会場が違うだけの bot は 1 ページで切り替える (価格差 bot・lstdip)。戦略が違って固有の数字がある bot はページを分ける。
    # 専用ページは、共通ページ (Bot 個別) と同じ形で bot を固定し、固有の段 (alt_pump_follow なら通知) を足したもの
    generic = PAGES["bot"]
    from tbf.registry import load_all

    assert set(OWN_PAGE) <= {b.id for b in load_all()}
    for b in OWN_PAGE:
        page = PAGES[b]
        # 頭は trade-bot-factory- が基本。40 文字に収まらない名前だけ trade-bot- に縮める
        assert page["uid"] in {p + b.replace("_", "-") for p in ("trade-bot-factory-", "trade-bot-")} and page["title"].startswith(b)
        (mode,) = page["templating"]["list"]
        assert mode["name"] == "mode" and f'bot="{b}"' in mode["query"]["query"]
        assert all(f'mode="$mode", bot="{b}"' in e for e in _exprs(page))
        fixed = json.loads(json.dumps(_own(generic), ensure_ascii=False).replace('bot=\\"$bot\\"', f'bot=\\"{b}\\"'))
        own = json.loads(json.dumps(_own(page)))
        if b == "alt_pump_follow":
            extra, own = own[:9], own[9:]  # いまのポジションと履歴・通知
            assert [p["type"] for p in extra] == ["table"] * 2 + ["stat"] * 4 + ["table"] * 3
            shift = max(p["gridPos"]["y"] + p["gridPos"]["h"] for p in extra) - 20
            for p in own:
                p["gridPos"]["y"] -= shift
        assert own == fixed, b
        for title in ("bot の比較", "保有中のポジション"):
            assert f'"page", "{page["uid"]}", "bot", "{b}")' in _panel(OVERVIEW, title)["targets"][0]["expr"]


def test_uids_of_the_former_pages_are_reused():
    # disableDeletion なので、uid を無くすと古いページが Grafana に残る
    assert {
        "trade-bot-factory", "trade-bot-factory-paper",
        "trade-bot-factory-monpump", "trade-bot-services",
    } <= {d["uid"] for d in PAGES.values()}
    assert OVERVIEW["uid"] == "trade-bot-factory"


def test_panels_do_not_overlap():
    for name, d in PAGES.items():
        seen = set()
        for p in d["panels"]:
            g = p["gridPos"]
            cells = {(x, y) for x in range(g["x"], g["x"] + g["w"]) for y in range(g["y"], g["y"] + g["h"])}
            assert g["x"] + g["w"] <= 24 and not cells & seen, (name, p["title"])
            seen |= cells


def test_overview_compares_all_bots_and_links_to_their_pages():
    panel = _panel(OVERVIEW, "bot の比較")
    assert panel["type"] == "table" and all(t["instant"] for t in panel["targets"])
    # 初回 tick の前の bot も出す
    assert "tbf_bot_errors_1h" in panel["targets"][0]["expr"]
    assert all('mode=~"$mode"' in t["expr"] for t in panel["targets"])
    # 過去にさかのぼる列は、いま動かしている bot に絞る (外した bot が「初回実行待ち」の行として残らないように)
    past = [t["expr"] for t in panel["targets"] if "_over_time(" in t["expr"]]
    assert past and all(e.endswith('and on (mode, bot) tbf_bot_errors_1h{mode=~"$mode"}') for e in past)
    merge, organize = panel["transformations"]
    assert merge["id"] == "merge"
    hidden = {k for k, v in organize["options"]["excludeByName"].items() if v}
    assert {"Value #" + t["refId"] for t in panel["targets"][1:]} <= set(organize["options"]["renameByName"]) | hidden
    # 戦略の説明は tbf_bot_info のラベルから。値 (いつも 1) の列は出さない
    (info,) = [t for t in panel["targets"] if "tbf_bot_info" in t["expr"]]
    assert "description" in info["expr"] and "Value #" + info["refId"] in hidden
    assert organize["options"]["renameByName"]["description"] == "戦略"
    uids = {d["uid"] for d in PAGES.values()}
    for title in ("bot の比較", "常駐の道具"):
        first = _panel(OVERVIEW, title)["targets"][0]["expr"]
        linked = set(re.findall(r'"page", "(trade-bot-[a-z0-9-]+)"', first))
        assert linked and linked <= uids
        m = re.search(r'"page", "trade-bot-factory-\$1", "service", "\((.+?)\)"', first)
        if m:
            assert {f"trade-bot-factory-{s}" for s in m[1].split("|")} <= uids


def test_live_and_paper_money_is_never_summed():
    for e in _exprs(OVERVIEW):
        if e.startswith("sum") and "_usd" in e:
            assert e.startswith("sum by (mode)"), e


def test_open_positions_show_direction_and_size_on_overview_and_each_bot_page():
    overview = _panel(OVERVIEW, "保有中のポジション")
    assert OVERVIEW["panels"].index(overview) == OVERVIEW["panels"].index(_panel(OVERVIEW, "bot の比較")) + 1
    tables = [(overview, 'mode=~"$mode"')]
    tables.extend((_panel(PAGES[name], "いまの持ち高"), select) for name, select in INDIVIDUAL.items())
    for table, select in tables:
        (t,) = table["targets"]
        assert t["instant"] and not t["range"] and t["format"] == "table"
        expr = t["expr"]
        # 同じ bot の代表値と取引所ごとの数量を二重に並べない。片側だけ残った場合も市場名を付ける。
        assert f'label_join(gap_paper_position_qty{{{select}}}, "instrument", " @", "market", "venue")' in expr
        assert f'or on (mode, bot) tbf_bot_position_qty{{{select}}}' in expr
        assert ") != 0" in expr and "sum(" not in expr
        calc, organize = table["transformations"]
        assert calc["options"]["unary"] == {"fieldName": "Value", "operator": "abs"}
        assert calc["options"]["alias"] == "数量"
        assert organize["options"]["renameByName"] == {"instrument": "銘柄", "Value": "売買"}
        side = next(o for o in table["fieldConfig"]["overrides"] if o["matcher"]["options"] == "売買")
        sell, buy = (m["options"] for m in next(p["value"] for p in side["properties"] if p["id"] == "mappings"))
        assert sell["from"] < sell["to"] == 0 == buy["from"] < buy["to"]
        assert (sell["result"]["text"], buy["result"]["text"]) == ("売り", "買い")


def test_open_positions_keep_modes_separate_and_link_to_the_correct_page():
    table = _panel(OVERVIEW, "保有中のポジション")
    expr = table["targets"][0]["expr"]
    assert "max by (mode, bot, instrument)" in expr
    assert 'tbf_unmanaged_position_qty{mode=~"$mode"} != 0' in expr and "管理外" in expr
    pages = set(re.findall(r'"page", "(trade-bot-[a-z0-9-]+)"', expr))
    assert pages == {PAGES[n]["uid"] for n in ("bot", "gap", "lstdip", "monpump", "services", *OWN_PAGE)}
    for p in (table, _panel(OVERVIEW, "bot の比較")):
        fields = {
            o["matcher"]["options"]: {prop["id"]: prop["value"] for prop in o["properties"]}
            for o in p["fieldConfig"]["overrides"]
        }
        assert "var-mode=${__data.fields.mode}&var-bot=${__data.fields.bot}" in fields["bot"]["links"][0]["url"]
        # Grafana はリンクの mode にマッピング後の表示文字を使う。
        for mode in ("live", "paper"):
            assert fields["mode"]["mappings"][0]["options"][mode]["text"] == mode


def test_bot_page_is_always_one_bot_in_one_mode():
    mode, bot = BOT["templating"]["list"]
    assert (mode["name"], bot["name"]) == ("mode", "bot") and not (mode["multi"] or bot["multi"])
    assert all('mode="$mode", bot="$bot"' in e for e in _exprs(BOT))
    assert _log_exprs(BOT) and all('unit="trade-bot@$mode.service"' in e for e in _log_exprs(BOT))


def test_bot_metrics_used_by_pages_exist():
    src = (ROOT / "tbf/worker/ops.py").read_text()
    names = {n for d in (OVERVIEW, BOT, PAGES["services"]) for e in _exprs(d) for n in re.findall(r"\btbf_[a-z0-9_]+", e)}
    assert len(names) > 15 and all(f'"{n}"' in src for n in names), names


def test_tool_metrics_used_by_pages_exist():
    for tool in ("pdxgap",):
        src = (ROOT / f"tbf/{tool}/metrics.py").read_text()
        names = {n for d in PAGES.values() for e in _exprs(d) for n in re.findall(rf"\b{tool}_[a-z0-9_]+", e)}
        assert len(names) > 5 and all(f'"{n}"' in src for n in names), names


def test_paper_tools_link_to_their_own_monitoring_pages():
    tools = _panel(OVERVIEW, "常駐の道具")
    first = tools["targets"][0]["expr"]
    assert '"page", "trade-bot-services"' in first  # 専用画面がない道具
    services = re.search(r'"trade-bot-factory-\$1", "service", "\(([^)]+)\)"', first)
    assert services and set(services[1].split("|")) == PAPER_TOOLS
    for name in PAPER_TOOLS:
        page = PAGES[name]
        assert page["uid"] == "trade-bot-factory-" + name
        assert page["title"].startswith(name)
        # 売買口座の無い道具は、共通の先頭に収集と観測を分けて表示する。
        top = page["panels"][:4]
        assert [p["type"] for p in top] == ["stat"] * 4
        assert [p["gridPos"] for p in top] == [p["gridPos"] for p in PAGES["redeem-paper"]["panels"][:4]]
        assert top[0]["targets"][0]["expr"] == f'up{{service="{name}"}}'
        clock = "redeempaper_last_sample_seconds" if name == "redeem-paper" else "exitpaper_last_success_seconds"
        assert clock in top[1]["targets"][0]["expr"] and "time()" in top[1]["targets"][0]["expr"]
        assert clock in top[2]["targets"][0]["expr"] and "last_failure_seconds" in top[3]["targets"][0]["expr"]
        assert all(f'service="{name}"' in e or e == "vector(0.02)" for e in _exprs(page))
        assert not any("tbf_bot_" in e or "or vector(0)" in e for e in _exprs(page))


def test_paper_tool_metrics_match_ledgers_and_keep_units_separate(tmp_path):
    import sqlite3
    from contextlib import closing
    from tbf.exitpaper.__main__ import initialize
    from tbf.exitpaper.metrics import render
    from tbf.redeempaper.book import Book
    from tbf.redeempaper.engine import Tick, UNIT

    def check_metrics(name, text):
        metrics = set(re.findall(r"\b(?:redeem|exit)paper_\w+", " ".join(_exprs(PAGES[name]))))
        assert len(metrics) >= 7
        assert all(f"\n{m}{{" in text for m in metrics), metrics

    with closing(Book()) as book:
        book.record(Tick("stETH", 1, 100, tokens=8 * UNIT, payout=8 * UNIT, gas=1))
        book.fault("ethereum", 110, "test", ["stETH"])
        check_metrics("redeem-paper", book.metrics())
    for model in ("rotation", "alusd"):
        path = tmp_path / f"{model}.sqlite"
        with closing(sqlite3.connect(path)) as db:
            initialize(db)
            event = "SKIP" if model == "rotation" else "RECHECK"
            body = ({"payout": 8 * UNIT} if model == "rotation" else
                    {"four": 100, "two": 80, "advantage": 15, "confirmed4": True, "confirmed2": False})
            db.execute("INSERT INTO samples VALUES (1,100,'hash',?,?,'{}')", (event, json.dumps(body)))
            db.execute("INSERT INTO failures VALUES (90, 'test')")
            db.commit()
        check_metrics(model + "-paper", render(path, model))

    redeem = PAGES["redeem-paper"]
    table = _panel(redeem, "5経路")
    assert all(t["instant"] and t["format"] == "table" for t in table["targets"])
    assert {"action", "reason", "route", "unit"} <= set(table["transformations"][1]["options"]["renameByName"])
    for unit in ("ETH", "BTC"):
        expr = _panel(redeem, f"決済損益の累計（{unit}）")["targets"][0]["expr"]
        assert "redeempaper_pnl_native" in expr and f'unit="{unit}"' in expr and "sum(" not in expr
    for e in _exprs(PAGES["alusd-paper"]):
        if "_usdc{" in e:
            assert "time() - 2100" in e and "exitpaper_last_failure_seconds" in e
    assert all("sum(" not in e for e in _exprs(PAGES["alusd-paper"]))
    assert not any("redeempaper_" in e for e in _exprs(PAGES["rotation-paper"]))


def test_service_summary_discovers_workers_and_services():
    expr = _exprs(PAGES["services"])[0]
    assert 'up{service!=""}' in expr
    assert 'up{job=~"trade-bot-(paper|live)"}' in expr


def test_monpump_page_uses_metrics_that_exist(tmp_path):
    from tbf.monpump import __main__ as app
    from tbf.monpump.strategy import enter, initial

    page = PAGES["monpump"]
    assert page["uid"] == "trade-bot-factory-monpump"
    book = initial(1000)
    enter(book, "A", 0, 1, 1, 100)
    book["poll"] = {"time": 1, "waiting": ["B"], "tags": {"B": 0}, "errors": ["scan:B"]}
    app.save(tmp_path / "paper.json", book)
    text = app.render_metrics(tmp_path / "paper.json", [])
    names = {n for e in _exprs(page) for n in re.findall(r"\b(?:monpump|tbf_bot)_[a-z0-9_]+", e)}
    assert len(names) > 15 and all(f"\n{n}{{" in text or f"\n{n} " in text for n in names), names
    assert all('unit="monpump-paper.service"' in e for e in _log_exprs(page))


def test_gap_paper_accounts_share_one_page_with_no_duplicate_service_rows():
    (bot,) = GAP["templating"]["list"]
    assert bot["name"] == "bot" and not bot["multi"] and not bot["includeAll"]
    assert {opt["value"] for opt in bot["options"]} == set("pdxgap|reyagap|nadogap|edgexgap|extendedgap|hlgap|astergap".split("|"))
    assert bot["current"]["value"] == "pdxgap"
    table = _panel(OVERVIEW, "bot の比較")
    assert f'"page", "{GAP["uid"]}", "bot", "(pdxgap|reyagap|nadogap|edgexgap|extendedgap|hlgap|astergap)"' in table["targets"][0]["expr"]
    assert "var-bot=${__data.fields.bot}" in json.dumps(table["fieldConfig"])
    tools = _panel(OVERVIEW, "常駐の道具")
    for target in tools["targets"]:
        assert all(f'service!="{s}"' in target["expr"] for s in ("pdxgap", "astergap-paper", "hlgap-paper", "reyagap", "nadogap", "edgexgap", "extendedgap", "monpump-paper"))
    # 旧 URL は配信・約定など Paradex 専用の詳細を残す。
    detail = PAGES["pdxgap"]
    assert detail["uid"] == "trade-bot-factory-pdxgap"
    assert _panel(detail, "できごと") and _panel(detail, "閉じていない取得 (持ち高")
    assert not any("order_distance_bps" in e for e in _exprs(detail))


def test_gap_panels_isolate_the_primary_paper_account_and_keep_comparisons():
    src = (ROOT / "tbf/pdxgap/metrics.py").read_text()
    comparisons = (_panel(GAP, "7 つの比較"), _panel(GAP, "保有中のポジション"))
    for panel in _panels(GAP):
        if panel in comparisons:
            continue
        for target in panel.get("targets", []):
            expr = target["expr"]
            assert 'mode="paper",bot="$bot"' in expr and "or vector(0)" not in expr
            assert all(f'"{name}"' in src for name in re.findall(r"\bgap_paper_[a-z0-9_]+", expr))
            if "乖離率別" in panel["title"] and target["refId"] == "B":
                assert re.fullmatch(r'\{__name__="\$\{bot\}_class_(realized_usdt|closed|excluded)",mode="paper",bot="\$bot"\}', expr)
                assert target["legendFormat"] == "{{class}}" and "pdxgap_class_" in src
            elif "乖離率別" in panel["title"] and target["refId"] == "C":
                assert re.fullmatch(r'\{__name__="\$\{bot\}_variant_(realized_usdt|closed|excluded)",mode="paper",bot="\$bot"\}', expr)
                assert target["legendFormat"] == "置き直し {{variant}}" and "pdxgap_variant_" in src
            elif "乖離率別" in panel["title"]:
                assert '__name__="${bot}_' in expr and '",mode="paper"}' in expr and 'gap_bp="500"' not in expr
                assert "or on ()" in expr  # 同じ主口座を 2 回表示しない
            else:
                assert "${bot}_" not in expr
    assert len([p for p in _panels(GAP) if "乖離率別" in p["title"]]) == 3
    # 期間別のリターンは、どのページにも共通の上部 (test_individual_pages_share_the_same_top) にある


def test_gap_ranks_current_entries_of_the_selected_bot():
    table = _panel(GAP, "指値に近い順")
    current, recent = table["targets"]
    # 同じ銘柄の両側や、過去にしか指値がない銘柄で行を増やさない。
    ranking = "bottomk(6, bottomk by (symbol) (1,"
    assert current["instant"] and ranking in current["expr"]
    assert recent["instant"] and "and on (symbol) " + ranking in recent["expr"]
    assert f"min_over_time({DISTANCE}[30m])" in recent["expr"]


def test_gap_distance_history_fixes_six_markets_for_the_whole_hour():
    history = _panel(GAP, "5分ごとの最短距離")
    assert history["type"] == "status-history" and history["timeFrom"] == "1h" and history["interval"] == "5m"
    target, = history["targets"]
    assert f"min_over_time({DISTANCE}[5m])" in target["expr"]
    # 評価時刻ごとに 6 銘柄を選び直すと、期間全体の行数が 6 を超える。
    assert "and on (symbol) bottomk(6," in target["expr"] and f"{DISTANCE}[1h] @ end()" in target["expr"]
    for panel in (history, _panel(GAP, "指値に近い順")):
        assert panel["fieldConfig"]["defaults"]["unit"] == "percent"
        for t in panel["targets"]:
            expr = t["expr"]
            assert "gap_paper_order_distance_bps" in expr and "market_gap" not in expr
            assert "clamp_min(" in expr and "/ 100" in expr


def test_gap_page_starts_with_a_comparison_of_the_seven_bots():
    # 共通の上部の下は 7 つの bot の比較。どれも主口座を 1 行ずつ。名前を押すと、下の表示がその bot に切り替わる
    src = (ROOT / "tbf/pdxgap/metrics.py").read_text()
    compare = _panel(GAP, "7 つの比較")
    assert compare["type"] == "table" and compare is _own(GAP)[0]  # 共通の上部のすぐ下
    bots = {o["value"] for o in GAP["templating"]["list"][0]["options"]}
    for t in compare["targets"]:
        expr = t["expr"]
        assert t["instant"] and "max by (bot) (" in expr and "$bot" not in expr and "gap_bp" not in expr
        assert set(re.search(r'bot=~"([a-z|]+)"', expr)[1].split("|")) == bots
        assert all(f'"{name}"' in src for name in re.findall(r"\bgap_paper_[a-z0-9_]+", expr))
    name = next(o for o in compare["fieldConfig"]["overrides"] if o["matcher"]["options"] == "bot")
    link, = next(p["value"] for p in name["properties"] if p["id"] == "links")
    assert link["url"] == "${__url.path}?var-bot=${__value.raw}&${__url_time_range}"


def test_gap_open_positions_pair_legs_by_bot_and_market_even_when_one_side_is_flat():
    table = _panel(GAP, "保有中のポジション")
    assert table is _own(GAP)[1] and table["type"] == "table"
    a, b, count, *money, by_mark, by_book = table["targets"]
    for t in (a, b, count):
        assert t["instant"] and not t["range"] and t["format"] == "table"
        assert 'gap_paper_position_qty{mode="paper",bot=~"pdxgap|reyagap|nadogap|edgexgap|extendedgap|hlgap|astergap"' in t["expr"]
        assert "$bot" not in t["expr"] and "$market" not in t["expr"]
    # 保有中の組だけを選び、0 の脚もそのまま表示。両側とも 0 の銘柄は載せない。
    assert 'venue=~"paradex|hyperliquid|aster"' in a["expr"]
    assert 'venue="binance"' in b["expr"]
    assert 'leg="entry"' in a["expr"] and 'leg="hedge"' in b["expr"]
    assert all('leg=""' in t["expr"] for t in (a, b))
    active = 'gap_paper_position_qty{mode="paper",bot=~"pdxgap|reyagap|nadogap|edgexgap|extendedgap|hlgap|astergap"} != 0'
    for leg in (a, b):
        assert leg["expr"].startswith("round(max by (bot, market)")
        assert leg["expr"].endswith(f"and on (bot, market) ({active})")
    assert count["expr"] == f"count by (bot, market) ({active})"
    merge, organize = table["transformations"]
    assert merge["id"] == "merge"
    assert organize["options"]["renameByName"] == {
        "market": "銘柄", "Value #A": "入口 (枚)", "Value #B": "ヘッジ (枚)", "Value #C": "保有状況",
        "Value #D": "in 時刻", "entry": "in 価格", "Value #E": "いまの価格", "Value #F": "含み損益",
        "Value #G": "残り (マーク)", "Value #H": "残り (板)",
    }
    src = (ROOT / "tbf/pdxgap/metrics.py").read_text()
    for t, basis in ((by_mark, "mark"), (by_book, "book")):
        assert t["instant"] and "gap_paper_remaining_gap_ratio{" in t["expr"] and f'basis="{basis}"' in t["expr"]
    assert '"gap_paper_remaining_gap_ratio"' in src
    for t in money:  # 銘柄の列の名前をそろえて、同じ行に並べる
        (name,) = re.findall(r"tbf_[a-z_]+", t["expr"])
        assert t["instant"] and f'"{name}"' in src and '"market", "$1", "instrument", "(.+)"' in t["expr"]


def test_gap_page_lists_closed_positions_of_the_selected_bot():
    src = (ROOT / "tbf/pdxgap/metrics.py").read_text()
    table = _panel(GAP, "$bot の終わったポジション")
    (t,) = table["targets"]
    assert t["instant"] and t["expr"] == 'tbf_trade_closed_timestamp_seconds{mode="paper",bot="$bot"} * 1000'
    assert '"tbf_trade_closed_timestamp_seconds"' in src
    (cols,) = [x["options"]["renameByName"] for x in table["transformations"] if x["id"] == "organize"]
    assert list(cols.values()) == ["銘柄", "in 時刻", "in 価格", "exit 時刻", "exit 価格", "損益", "損益 %", "集計"]


def test_bot_page_lists_recent_fills_newest_first():
    table = _panel(BOT, "約定の履歴")
    assert table["type"] == "table"
    (target,) = table["targets"]
    assert target["instant"] and target["expr"] == 'tbf_fill_timestamp_seconds{mode="$mode", bot="$bot"} * 1000'
    organize, convert, sort = table["transformations"]
    names = organize["options"]["renameByName"]
    # ラベルに入れて出している項目 (tbf/worker/ops.py) を全部、日本語の列名で出す
    src = (ROOT / "tbf/worker/ops.py").read_text()
    assert all(f"{label}=" in src for label in names if label != "Value")
    assert [names[k] for k in sorted(organize["options"]["indexByName"], key=organize["options"]["indexByName"].get)][:3] == ["時刻", "銘柄", "売買"]
    # 数字の列はラベル (文字) なので、色付けや桁そろえのために数に直す。値段は銘柄で桁が違うので、丸めずそのまま出す
    assert {c["targetField"] for c in convert["options"]["conversions"]} == {"数量 (枚)", "手数料", "実現損益"}
    assert sort["options"]["sort"] == [{"field": "時刻", "desc": True}]
    assert table is _own(BOT)[0]  # 共通の上部のすぐ下


def test_page_ids_fit_grafanas_limit():
    # Grafana は 40 文字を超える uid のページを読み込まない (一覧からのリンクも切れる)。
    for name, page in PAGES.items():
        assert len(page["uid"]) <= 40, name


def test_alt_pump_follow_shows_open_positions_and_round_trips():
    page = PAGES["alt_pump_follow"]
    now, past = _panel(page, "いま持っているポジション"), _panel(page, "終わったポジション")
    src = (ROOT / "tbf/worker/ops.py").read_text()
    names = {n for p in (now, past) for t in p["targets"] for n in re.findall(r"tbf_[a-z0-9_]+", t["expr"])}
    assert len(names) == 5 and all(f'"{n}"' in src for n in names)
    (cols,) = [t["options"]["renameByName"] for t in past["transformations"] if t["id"] == "organize"]
    assert list(cols.values()) == ["銘柄", "in 時刻", "in 価格", "exit 時刻", "exit 価格", "損益", "損益 %"]
