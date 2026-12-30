# dYdX BTC オラクル更新のペーパー検証

BTC が他市場で急変して戻った後、dYdX では遅れたオラクル更新に伴って清算売買が発生するかを調べる。公開 WebSocket のみ。鍵や口座は不要で、取引所への発注機能は持たない。VPS では自動起動しない。

## 起動

リポジトリ直下で実行する。

```bash
uv run --frozen python -m tbf.dydxpaper run --seconds 300
uv run --frozen python -m tbf.dydxpaper report
```

- `--seconds` を省くと Ctrl-C まで監視する。OS の時刻を同期しておく。
- ログは `data/dydxpaper/events.jsonl` に追記。変更する場合は run と report に同じ `--log パス` を付ける。異なる条件を比較するときはログを分ける。
- report はログ全体を集計し、末尾に最新の進捗を表示する。監視可能回数は約50msごとに両市場とオラクルが有効だった回数。オラクル件数は初期価格を含む。
- 終了コード 1 は有効な監視区間なし、2 は保有中の切断・停止や決済不能など。未決済、評価不能があるときの純損益は決済できた部分だけ。実行ごとに新規状態で始め、前回の仮ポジションは引き継がない。

## 記録と再生

```bash
uv run --frozen python -m tbf.dydxpaper run --seconds 180 --record data/dydxpaper/sample.jsonl.gz
uv run --frozen python -m tbf.dydxpaper replay data/dydxpaper/sample.jsonl.gz
```

`--record` は正規化した全入力とタイマーを受信順に圧縮保存する。既存ファイルは上書きしない。通常のイベントログより容量が大きい。replay は記録時の設定と受信時刻を使い、外部に接続せず通常ログにも追記しない。

run と replay は任意の `--config パス` で [Config](../tbf/dydxpaper/engine.py) の項目だけ上書きできる。例えば遅延に対する感度を見る TOML は次の通り。

```toml
entry_delay_ms = 600
hedge_delay_ms = 400
exit_delay_ms = 600
```

## 仮説と既定値

1. [dYdX の公開配信](https://docs.dydx.xyz/indexer-client/websockets)から BTC-USD のオラクル・板・約定を取得。[Binance BTCUSDT 無期限先物](https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams/Individual-Symbol-Book-Ticker-Streams)の最良気配を外部価格と仮想ヘッジに使う。1 bp は 0.01%。
2. 外部の仲値とオラクルの比を約30秒の指数平均で補正する。直近1.5秒以内に外部が12 bp以上動き、補正後のオラクルとの乖離も同方向に12 bp以上なら候補にする。急落なら買い、急騰なら売り。
3. 候補発生から1.5秒以内に外部が極値から4 bp以上戻り、まだオラクルが補正後の極値に到達していなければ、そこからさらに22 bp外側に仮指値を置く。発注遅延300ms、期限2.5秒、上限0.003 BTC、1組限定。到達時に反対側の板にぶつかる注文は見送る。
4. 有効期間中に指値を厳密に通り抜けた反対向きの dYdX 約定だけを証拠にする。最初の1件の数量と注文上限の小さい方を指値で約定扱いにし、残りは破棄する。通常約定も含め、ADL・履歴・重複・発生時刻が有効化以前の約定を除外する。通知の遅れは最大3秒まで待つ。
5. 約定の受信から200ms以後の新しい気配で同量を逆方向にヘッジする。Binance の最低数量・刻み0.001 BTCと最低額50 USDTに合わないときは dYdX 側だけを手仕舞う。両脚での費用後の試算が +3 bp、−30 bp に達するか、約定受信から10秒で決済を判断し、さらに300ms後以降の新しい気配を使う。最良気配の数量が足りないときは待つ。ヘッジや決済の予定から3秒超過で評価不能として停止する。
6. 手数料は仮定。dYdX 指値1 bp、成行5 bp、ヘッジ先は片道5 bp。成行ごとに不利な方向へ1 bpを加える。USD・USDT・USDCを等価とし、資金調達・証拠金拘束・清算リスクは未反映。

## 結果の読み方

- `shock` は候補、`quote` は仮指値、`resting` は有効化。遅れて受け取った情報を過去の注文に使わない。外部板750ms、dYdX板1.5秒、オラクル120秒を超える古いデータで新規発注しない。初期オラクルとdYdXの板には発生時刻がないため受信時刻を使う。
- `oracle_price` はオラクル更新と到着の遅れ、`oracle_hit` は候補発生後に予測水準へ到達した更新。指値が先に間に合ったかは `after_activation` を確認する。`fill.oracle_seen` は、指値有効化後かつ約定発生前の更新を約定通知までに観測できた場合だけ真になる。
- `liquidation` は市場の清算約定。`fill` は仮約定。`close` に両脚の価格、保有ms、手数料・純損益を記録する。清算と通常の双方を集計し、片脚で撤退したものは `reason=unhedgeable` で区別する。
- 外部価格の極値はオラクルの代理値。全口座の証拠金やバリデータの投票内容を復元していないため、個別の清算額や清算注文の許容価格は分からない。[更新の仕組み](https://docs.dydx.exchange/introduction-onboarding_faqs#pricing)と[清算の仕組み](https://docs.dydx.xyz/concepts/trading/liquidations)を参照。
- [ノード間の板の違い](https://docs.dydx.xyz/concepts/trading/limit-orderbook)、注文の到着順、取消中の追加約定、実際の遅延は再現できない。価格の貫通は自分の約定を保証しない。閾値は未最適化。清算通知後に同じ清算価格で約定できたとは扱わない。
