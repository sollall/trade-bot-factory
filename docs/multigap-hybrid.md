# 指値と成行を併用する multigap の paper

Paradex、Reya、Nado、edgeX、Extended の板と Binance USD-M を同時に監視する。銘柄が同じなら DEX 同士でもヘッジする。公開データ専用で、認証・発注・資金移動は行わない。

## 手元で試す

Linux でリポジトリ直下から実行する。時計を同期しておく。

```sh
uv run python -m tbf.multigap.hybrid markets
uv run python -m tbf.multigap.hybrid run --seconds 600
uv run python -m tbf.multigap.hybrid report --pairs
```

`markets` の各列は取引所、現地の識別子、共通銘柄、数量換算倍率、指値の刻み幅。末尾が `-` の行は指値対象外。`run` は秒数を省くと Ctrl+C まで続く。設定は [multigap-hybrid.toml](../multigap-hybrid.toml)、記録は `data/multigap/hybrid.sqlite`。条件を変える場合は `--config 試験用.toml --db data/multigap/別名.sqlite` を指定する。集計時も同じ `--db` を指定する。DB の同時実行と条件の混在は拒否する。

## 設定と判定

- `[fees]` は有効な取引所と手数料の仮定値。順に maker と taker、単位は bp（100 bp が 1%）。Binance は指値の基準とヘッジ専用。無効にしたい DEX は fees の行と対応する maker 表を両方外す。
- `[maker.取引所]` の銘柄は設定例。Binance の USDT 無期限の銘柄名で指定する。例えば `STRKUSDT = 500` は Binance の買い気配から 5% 下と売り気配から 5% 上。価格は現地の刻みで外側に丸める。5 秒ごとに板が新しければ更新し、500 ms 後に有効になる。発注判断時と反映時に既に板を跨ぐ側を外す。反対方向の公開約定が指値を通過した場合のみ、その取引量の 50% を上限に仮想約定させる。同値は含めない。
- 成行は maker 表にない銘柄も比較する。起動時に Binance と照合できた無期限が対象。銘柄別名、価格と数量の倍率を合わせ、基準との価格差が約 10% を超える市場は除外する。マーク価格はこの照合用。設定した取引所の取得失敗や指値銘柄が一意に特定できない場合は起動しない。
- 安い側の ask と高い側の bid で乖離 50 bp 以上、収束時の概算で手数料 4 回と滑り 4 回を引いて 10 bp 以上の組を探す。100 ms 後に同じ入口と方向で再評価し、両方の板に残る数量まで縮小する。10 USD 未満は見送る。`taker_enabled = false` で成行からの新規を止められる。
- どちらの入口も片側 1,000 USD まで。同一銘柄 1 件、全体 4 件、1 取引所 2 件まで。未ヘッジの間は全体の新規を止める。入口約定の 100 ms 後から、他の取引所のうち全量を反対売買できる最良の手数料込み価格を選び直す。差が消えてもヘッジする。3 秒たつと入口での撤退を優先し、板がなければ再試行する。
- ヘッジ後は反対売買できる価格で残りの差が 5 bp 以下、または入口から 300 秒で閉じる。両側とも全量を処理できるまで待つため、時間は保証されない。成行には毎回 1 bp の不利な滑りを加える。決済後 30 秒は同じ銘柄を休む。
- 2.5 秒超の古い板は使わず、入口の比較と両側決済は時刻差 1 秒以内。edgeX の時刻には受信時刻を使う。銘柄一覧の取得は起動時のみ。監視は WebSocket を分割して順に購読する。Extended の約定は全市場配信から設定銘柄を選ぶ。実注文の API 制限は検証していない。

## 結果の読み方

1 分ごとと終了時に、受信した市場数と、その時点で新鮮な板の数を表示する。無更新、休場、配信の遅れ等で両者は異なる。Nado は購読直後の板が届かない場合がある。

`report --pairs` は入口別の累計と、決済した銘柄とヘッジ先ごとの勝数、時間切れ、粗損益、手数料、純損益を表示する。未決済の評価損益は含まない。

| 記録 | 意味 |
|---|---|
| quoted / trades | 仮の指値を有効にした回数（片側以上） / 指値対象の公開約定受信数 |
| signals / expired / interrupted | 成行候補数 / 再確認で見送り / 他の約定や配信リセットで中断 |
| entry / hedge / late | 入口約定 / ヘッジ成立 / 未ヘッジ期限超過 |
| close / flatten | 両側決済 / ヘッジできず入口だけ決済 |

SQLite の `hybrid_log` に各段階の明細、`hybrid_open` に未決済、`hybrid_stats` に件数を保存する。再起動後は建玉と決済後の待機を引き継ぐ。未約定指値や成行候補は破棄し、停止中の約定は復元しない。停止時間も保有時間に含む。

最良気配だけを使う試算。注文の順番、取引所ごとの値幅制限や最低数量、同時約定と取消の競合、清算、funding、証拠金、決済通貨の差、約定の取り消し、出口の通信遅延は再現しない。特に Reya は公開された ORDER_MATCH だけを使い、仮約定が取り消されたときの片側リスクを含まない。手数料と各種の遅延は仮定値であり、短時間でシグナルが出ても収益性は判断できない。

## VPS での常駐

自動更新を使う場合、[multigap-paper.service](../deploy/services/multigap-paper.service) を含む版の適用時に起動する。サービス用の鍵や env ファイルは不要。起動前の `check` ではネットワークや実 DB に触れず設定と依存の読み込みを確認する。起動後は約 1 分おきに取引所ごとの板の受信数を記録する。

```sh
systemctl is-active multigap-paper
sudo journalctl -u multigap-paper --since '10 minutes ago' --no-pager
curl -fsS http://127.0.0.1:8804/metrics
cd /opt/trade-bot-factory
sudo -u tradebot /opt/trade-bot-venv/bin/python -m tbf.multigap.hybrid report --pairs --db /var/lib/trade-bot-multigap-paper/hybrid.sqlite
```

`multigap_last_step_seconds` が進み、`multigap_books` の fresh が取引所別に更新されることを確認する。未ヘッジは `multigap_positions` の unhedged、決済損益は `multigap_net_usd`。DB の設定と異なる版では起動しない。条件を変える前に未決済を確認し、新しい試験には別の DB パスを用意する。異常終了後は 60 秒待って再試行する。
