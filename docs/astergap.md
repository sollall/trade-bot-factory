# Aster・Hyperliquid での指値と Binance ヘッジのペーパー

Aster と Hyperliquid でそれぞれ指値を模擬し、同じ銘柄の Binance USDT 無期限契約で反対売買を模擬します。公開配信だけを使い、API キーは不要です。実注文は送りません。

## Bot 一覧で比較する paper 口座

| Bot | 指値側の設定 | 対象 | 比較表に入れる距離 | 追加の観測 | サービス | 監視ポート |
|---|---|---:|---:|---|---|---:|
| gap-aster | [Aster](../gap-aster.toml) | 26 銘柄 | ±5% | ±5.5%・±6% | [gap-aster](../deploy/services/gap-aster.service) | 8797 |
| gap-hyperliquid | [Hyperliquid](../gap-hyperliquid.toml) | 10 銘柄 | ±5% | なし | [gap-hyperliquid](../deploy/services/gap-hyperliquid.service) | 8798 |

- [常駐コマンド](../tbf/astergap/bot.py) は設定ファイルの指値額と距離を上書きします。各 bot の仮想元本は 1,000 USD、指値は片側 1,000 USD 相当、全銘柄の保有上限は各条件 30,000 USD 相当です。仮想元本はリターンを比較するための基準です。証拠金や清算は模擬しません。
- 「Bot 一覧」で paper を選ぶと各市場が 1 行ずつ表示されます。名前を押すと「価格差 bot (paper)」が開き、上部の bot 選択で gap-paradex・gap-hyperliquid・gap-aster を切り替えられます。Aster の 5.5% と 6% は同じ配信を使う比較用です。乖離率別のグラフにだけ表示し、口座や全体の損益には加えません。
- [指値に近い順・30 分の推移・5 分ごとの最短距離](pdxgap.md#grafana-で見る) は ±5% の口座のみを対象にします。Aster と Hyperliquid は、両市場の板やマーク、Binance の基準値などが有効な銘柄の入口指値だけを表示します。表の銘柄名を押しても選択中の bot は変わりません。
- 評価額は元本に、既存の累計実現損益と両脚の未決済損益を足します。計上済みの手数料・推定資金調達は含み、今後の決済費用と滑りは含みません。価格が古い銘柄が 1 件でもある間は、評価額・リターン・現在の DD を空欄にします。配信欠損・再起動・ヘッジ失敗などで決済時の集計から外れる保有は、評価にも入れません。件数を「評価外の保有」に出します。診断用の未決済評価には、価格が揃えば除外候補も表示します。
- 24 時間・7 日・30 日のリターンは期間両端の評価額の差を元本で割ります。記録が揃うまでは空欄です。DD は元本と計測以降の最高評価額を基準に計算し、約定などの保存時と既定 5 秒の観測時に更新します。個別ページの最大 DD は保存した最高値と最大下落率を引き継ぎ、一覧の 30 日最大 DD は Prometheus 収集値を使います。過去に未記録の最高値は補いません。

## 常駐と保存先

VPS の自動更新が有効な場合、main へのマージ後に既存の Aster サービスを更新し、Hyperliquid のサービスを追加します。両方とも終了期限なしで稼働します。配信切断時は再接続し、10 分間どの銘柄も両市場の価格が揃わなければ異常終了し、systemd が 45 秒後に再起動します。

- 記録の場所は、前の名前 (astergap・hlgap) のまま使い続けます。
- Aster は既存の `/var/lib/trade-bot-astergap-paper/1000usd-{500,550,600}bp/` の累計・保有・約定履歴を引き継ぎます。500 bp の `state.json` に口座成績が加わります。
- Hyperliquid は `/var/lib/trade-bot-hlgap-paper/1000usd-500bp/` で新しく記録します。ローカルの 24 時間比較や 10,000 USD の試験は混ぜません。
- サーバー上のレポートは、サービスと同じ権限でリポジトリのルートから読みます。

```bash
cd /opt/trade-bot-factory
sudo -u tradebot /opt/trade-bot-venv/bin/python -m tbf.astergap.bot report --dir /var/lib/trade-bot-astergap-paper --hours 24
sudo -u tradebot /opt/trade-bot-venv/bin/python -m tbf.astergap.bot report --venue hyperliquid --dir /var/lib/trade-bot-hlgap-paper --hours 24
```

### 手元で確認する

ローカルの [Aster](../deploy/user/astergap-paper.service) は 2026-12-27 22:36 JST に開始しました。[Hyperliquid のユーザーサービス](../deploy/user/hlgap-paper.service) も、両市場に対応した版が入った `~/tbf-astergap` を使う設定です。稼働中は作業ツリーを移動・削除しないでください。手元の保存先はそれぞれ `data/astergap-paper` と `data/hlgap-paper` です。VPS の履歴とは独立しています。

```bash
cd ~/tbf-astergap
.venv/bin/python -m tbf.astergap.bot config
.venv/bin/python -m tbf.astergap.bot config --venue hyperliquid
.venv/bin/python -m tbf.astergap.bot report --hours 24
.venv/bin/python -m tbf.astergap.bot report --venue hyperliquid --hours 24 --json
systemctl --user status astergap-paper.service --no-pager
journalctl --user -u astergap-paper.service -n 30 --no-pager
curl -fsS http://127.0.0.1:8797/metrics
```

- `--hours 24` は直近 24 時間に両脚が閉じた取引を集計します。省略時は累計です。口座の評価額は期間指定にかかわらず最新の保存時点を使います。決済件数には除外分も含みます。「入口額比」は集計対象の純損益をその指値側の入口約定額で割った値です。元本比のリターンとは分母が異なります。
- 起動時、約 15 秒後、以降は約 1 分ごとや約定時に保存します。保存から 120 秒を過ぎたら「更新停止」と表示します。時刻は UTC です。
- ローカルで停止と自動起動の解除をする場合は `systemctl --user disable --now astergap-paper.service`、登録と起動には `systemctl --user enable --now "$HOME/tbf-astergap/deploy/user/astergap-paper.service"` を使います。Hyperliquid の場合はサービス名を `hlgap-paper.service`、監視ポートを 8798 に読み替えてください。

## 1,000ドルと1万ドルを同時に測る

`compare` は片側上限を1,000ドルと1万ドルに固定し、同じ市場の配信を一度だけ購読する。両ケースに同じ時刻で同じデータを渡し、仮想の板の消費、指値、保有、損益をそれぞれ記録する。銘柄や手数料などの設定は市場内で共通。全銘柄の上限はどちらも30,000ドル。仮想的に同じ流動性を使うので、損益の合算はできない。

作業ツリーのルートで市場ごとに別端末から起動する。下記は24時間で自動停止する例。起動中に同じ保存先で重ねて実行する必要はない。

```bash
uv run --frozen python -m tbf.astergap compare --seconds 86400
uv run --frozen python -m tbf.astergap compare --venue hyperliquid --seconds 86400
```

集計は実行中でも停止後でも読める。途中経過の保存は起動15秒後、以降は約1分間隔と約定などの発生時。再開時は同じ保存先の記録を引き継ぐ。

```bash
uv run --frozen python -m tbf.astergap summary
uv run --frozen python -m tbf.astergap summary --venue hyperliquid
uv run --frozen python -m tbf.astergap report --dir data/astergap-compare/1000
uv run --frozen python -m tbf.astergap report --dir data/hlgap-compare/10000
```

- 保存先は Aster が `data/astergap-compare/{1000,10000}`、Hyperliquid が `data/hlgap-compare/{1000,10000}`。各ディレクトリの `state.json` に銘柄別の観測回数 `depth_samples` と板の条件を満たした回数 `depth_covered` を保存する。通常の単独実行と保存先を分けている。
- 「両側の板が上限以上」の母数は両市場の板・マーク価格と Binance の約定値が有効な銘柄を5秒ごとに数えたもの。分子は Binance の買い板と売り板それぞれの上位20段の表示額がともに指値上限以上だった回数。片側ごとに価格と数量の積を合算する。これは平常時を含む板の厚さの比較。実際のヘッジは約定後に必要な数量・方向で1秒後の板を別途判定する。
- 「未確定」は損益に採用できる決済がまだないことを示す。未決済やヘッジ失敗の件数と理由も各サイズの `report` で確認する。時間帯・銘柄・残った持ち高が異なる場合、損益だけで優劣を決められない。

### Hyperliquid 側の違い

[gap-hyperliquid.toml](../gap-hyperliquid.toml) の10銘柄は2026-11-27〜12-26 UTCに5%超の乖離後、同じ時間の終値差が0.5%以内だったもの。名前は Binance の USDT シンボルに揃え、Hyperliquid では末尾の USDT を除いた標準の無期限契約だけを使う。USD・USDC・USDT は等価と仮定。個別口座の証拠金、価格制限、建玉上限、通貨間の価格差は未反映。

- [公開 WebSocket](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/websocket/subscriptions) の trades、l2Book、activeAssetCtx を使う。取引は銘柄・取引時刻・取引IDで重複を除く。接続前の取引は捨てる。板は高速更新の購読を指定し、古い板は利用しない。
- [価格の有効桁と数量の刻み](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/tick-and-lot-size) に合わせて指値を外側に丸める。[最低注文額](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/error-responses) は10ドル、[maker 手数料](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/fees) は基本料率0.015%と仮定。[資金調達](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/funding) は毎正時の直前に受け取ったオラクル価格と配信レートから推定する。
- 取引記録の `venue` は `hyperliquid` と `binance`。共通項目の `pdx_pos` は指値側の持ち高。

## Aster 単独の実行

作業ツリーのルートで実行する。Python 3.12 以降とプロジェクトの websockets を使う。

```bash
uv run --frozen python -m tbf.astergap check --seconds 30
uv run --frozen python -m tbf.astergap run
uv run --frozen python -m tbf.astergap report
```

- `check` は公開配信と模擬指値を確認して終了する。記録は残さない。時間内に Aster の約定が来ない銘柄もある。
- `run` は Ctrl+C または SIGTERM で停止する。短時間で終える場合は `--seconds 300` などを指定する。開始15秒後、その後は1分ごとに状況を出す。別端末から `report` を実行できる。
- `--config 別の.toml --dir data/astergap-small` で異なる条件を記録できる。設定・市場リストを変えたときは保存先を分ける。集計時にも同じ `--dir` を指定する。同じ保存先での二重起動を防ぐ。
- 再起動すると未決済分の追跡を続ける。過去の指値は消去し、板と基準値を取り直す。再起動や配信の中断をまたぐ取引は集計から除く。保有中の銘柄が取引所の一覧から消えていた場合は停止して以前の記録を保つ。

## Aster で何を測るか

2026-11-27〜12-26 UTC の履歴で Binance の同じ時間の高値または安値をさらに5%超えて取引された Aster のうち、該当方向の通過額が1時間に1,000ドル以上だった26銘柄を固定した。損失例や未決済例も含めた。過去の銘柄選定に使った1,000ドル条件や時間足の結果は、運転中の売買判定には使わない。

1. 同じ単位の取引中の USDT 無期限契約を起動時に照合し、価格・数量の刻み、最小額、数量の上下限などを取得する。Aster と Binance のマーク価格が10%超ずれたら新規指値を見送る。
2. 5秒おきに直近10秒以内の Binance 約定値を基準に、Aster で上下5%離れた指値を模擬する。変更・取消は500ms後に反映。片側上限10,000 USDT、Aster の全銘柄合計は新規約定時のマーク価格換算で30,000 USDTを上限にした。値動きによって評価額が上限を超えることはある。
3. 即時約定になる指値を拒否する。売買方向の合う [Aster の公開約定](https://asterdex.github.io/aster-api-website/futures/websocket-market-streams/) が指値を厳密に通過したら、その数量の50%を上限に刻みに合わせて取得する。最初の約定で両側の入口を取り消す。Aster は上位5段を使用。自分より前の注文量は見える範囲で記録する。
4. 受信から1秒後までに届いた Binance の上位20段を順に使い、全量を埋められるときの加重平均価格でヘッジする。同じ板の更新番号の数量を二度使わない。2秒超古い板、数量不足、通常の注文で最小額未満などの場合は約定を作らず、残りを再試行する。失敗のあった取引は損益から外す。
5. 最初の約定から1秒経過後の5秒刻みで、Binance の基準値に反対向きの Aster 指値を置く。決済できた量に応じて Binance 側を戻す。24時間を過ぎたら印を付け、指値を続ける。Aster 側がゼロになり、約定時点の Binance 残高を減らす範囲に限り、[決済専用注文の最低額の例外 (−4164)](https://developers.binance.com/docs/derivatives/usds-margined-futures/error-code) を適用する。数量の上下限、板の鮮度・厚み、手数料は通常と同じ。Aster 側の端数は残りうる。
6. 両側の持ち高がゼロになった分だけ、約定代金の差から手数料を引き、推定資金調達を加える。比較用の手数料仮定は Aster maker 0.005%、Binance taker 0.05%。資金調達は両市場の配信が示す次回時刻に、直前のマーク価格・率・ポジションから推定する。口座の手数料や実際の精算値は参照しない。

## 読み方と限界

gap-aster の「エラー (1 時間)」には主口座のヘッジ失敗と配信切断が含まれる。同じ残高への再試行も、失敗するたびに 1 件と数える。定期ログの `session.hedge_size` は数量や最低額による拒否、`session.hedge_reduce_only` は最低額未満で成立した Binance 側の決済の起動後累計。再起動をまたいだ取引は、決済できても損益集計には戻さない。

`data/astergap/` の `state.json` は設定、保有中の両脚、累積件数、直近の運転状況。`entry_samples` は5秒ごとの確認時に片側以上の入口があった回数を銘柄別に記録する。稼働時間の近似に使える。`fills.jsonl` は仮想約定、`episodes.jsonl` は決済済みの一連の取引、`gaps.jsonl` は再接続時の欠損区間。各ログは対象が初めて発生したときに作成する。共通の gap-paradex エンジンの内部項目 `pdx_pos` と `funding_pdx` はここでは Aster 側を指す。約定の `venue` には `aster` または `binance` を記録する。

`report` の純損益には未決済、配信欠損、再起動、ヘッジの失敗、資金調達の不明、遅延約定などが含まれない。除外理由は複数付く場合がある。未決済の両側の数量と除外件数を併せて確認する。除外が多いと損益が良く見える可能性がある。表示板の消失、待ち行列、隠れた注文、自己の価格への影響、強制清算、証拠金は再現できない。新しい期間の観測が必要。

```bash
uv run --frozen pytest -q tests/test_astergap.py tests/test_astergap_bot.py tests/test_gap_compare.py tests/test_pdxgap.py tests/test_dashboards.py
```

## 乖離率だけを変える短時間のペーパー

`tbf.astergap.thresholds` は既存の `compare` と別の場所に保存する。1つの配信を受信時刻ごとに全条件へ配り、指値・決済・板の消費は条件ごとに独立して記録する。既定では上限1,000ドル、0.5%、1%、2%、3%、4%、4.5%、5%、6%、7.5%を300秒だけ観測する。最終的な損益は相場が動いて取引が成立してから評価する。短時間でのゼロ件は候補を外す根拠にならない。

```bash
uv run --frozen python -m tbf.astergap.thresholds run --cap 1000 --bp 400 450 500 550 600 650 750 --seconds 300
uv run --frozen python -m tbf.astergap.thresholds report
uv run --frozen python -m tbf.astergap.thresholds run --venue hyperliquid --seconds 300
uv run --frozen python -m tbf.astergap.thresholds report --venue hyperliquid
```

`--bp` の100が1%に相当する。各条件のファイルは `data/astergap-thresholds/1000usd-500bp/` など。以前の試験と混ざらないように、別の期間を計測するときは新しい `--dir` を指定し、集計でも同じ場所を指定する。各試験の共通観測時間を確認し、除外・保有中の数量とあわせて解釈する。
