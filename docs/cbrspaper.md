# CBRS 資金調達率差のペーパー観測

Lighter の CBRS（市場175）を売り、Hyperliquid の xyz:CBRS を同じ枚数買う。公開 REST だけを使う。鍵、口座接続、実発注機能はない。価格・金利の通貨を米ドル相当として比較する。試験用の設定で、実際の手数料区分、日本からの取引可否、利益の再現性は未確認。

## 使い方

```sh
python3 -m tbf.cbrspaper once
python3 -m tbf.cbrspaper run --cycles 3 --metrics-port 8804
python3 -m tbf.cbrspaper report
```

- 通常は `data/cbrspaper.sqlite`、VPS の [cbrs-paper](../deploy/services/cbrs-paper.service) は `/var/lib/trade-bot-cbrs-paper/paper.sqlite`。集計対象は `report --db ファイル名` で指定する。同一台帳には観測プロセスを1つだけ起動できる。
- `http://127.0.0.1:8804/metrics` の `bot="cbrs_funding"` を確認する。未評価・通信障害・150秒超の更新停止では評価額を出さない。
- SQLite の samples に判定、時刻（UTC 秒）、両市場の売買平均価格、7日差、評価額と口座を記録する。SKIP・ERROR は14日保存。rates に突合した時間別の金利と Lighter の単位当たり支払額、payments に保有中の時間別の仮想受払いを残す。

## 判定と損益

1. 60秒ごとに両市場の公開板と銘柄情報を並列取得する。取得に5秒超、Hyperliquid の板時刻との差が5秒超、銘柄の不一致、板の逆転、全量を売買できない場合は約定を作らない。Lighter の板は取得時刻で代用するため、完全な同時性は確認できない。
2. 仮想元本は両市場に各500ドル。片側の予算は500ドルと両残高の最小値の95%。高い方の最良売値で0.01枚単位に切り捨て、両市場で板の数量を積み上げて全量の平均価格を求める。売りは買い板、買いは売り板に当てる。手数料と滑りの仮定は各約定6bp。両側の平均価格から計算した中値の乖離が0.8%を超える場合や毎正時の前後1分は新規に入らない。
3. 直近168時間の両市場の時間別の確定率が揃ったときだけ、その差（Lighter − Hyperliquid）の合計を30日換算する。往復の売買価格差と4約定分の費用をオラクル価格で割り、さらに5bpを加えた水準を超えれば仮想建玉を作る。この外挿は入口の条件にだけ使う。
4. 建てた後の各正時から [Lighter](https://mainnet.zklighter.elliot.ai/api/v1/fundings?market_id=175&resolution=1h&count_back=1) の value（long 支払いなら受取、short なら支払）と [Hyperliquid の資金調達率](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/funding) × 正時前180秒以内の直近オラクル価格の差に数量を掛ける。Lighter の rate はパーセントを100で割り、Hyperliquid は小数のまま用いる。正時の実際のオラクル価格や口座の実受取額との一致は保証しない。各時刻につき一度だけ計上し、未取得の金利や直前価格を補間しない。
5. 反対売買と費用を含めて毎回評価する。保有30日、7日差がゼロ以下、価格乖離2%超、いずれかの市場の評価額250ドル以下で両方を閉じる。再開まで最低1時間空ける。250ドル以下ならその後の新規取引を止める。資金移動、強制清算、片約定、観測間の値動きは再現しない。
6. REVIEW は板や受払いの欠測。保有を維持し、決済も評価も保留する。停止が正時に重なり直前価格が欠けた場合は自動復帰できない。証跡を保持し、別の試行には別台帳を使う。
