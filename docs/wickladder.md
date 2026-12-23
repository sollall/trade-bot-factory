# 薄い DEX プールに置きっぱなしの指値 (ペーパー運用)

同じ組のプールが 2 つあるとき (例: XAUt/USDT の 0.05% と 0.3%)、薄い方は大口が来ると値段が走ります。
その走った先に指値を置いておいたら、刺さったか・儲かったかを、実際のスワップを見ながら記録します。
**売買はしません。秘密鍵も不要です。** `bots/` の paper とは別の、手元や VPS で動かす道具です。

## 仕組み

```
 厚いプール = 基準。薄いプール = 指値を置く先
   買い: 基準 × (1 - offset - width) 〜 基準 × (1 - offset) にクオートを置く
   売り: 基準 × (1 + offset) 〜 基準 × (1 + offset + width) にアルトを置く
 基準が recenter_pct 動いたら置き直す (基準は react_delay_sec 前までの値段しか見えない)
 薄いプールのスワップが注文に触れたら、react_delay_sec 後に外して、基準の値段で手仕舞う
```

指値は「片側だけの集中流動性」として置く想定です。この型は、外す前に値段が戻ると、元のトークンに戻ります
(約定が取り消されたのと同じ)。そこで、1 回触れるごとに 2 通りの損益を記録します。

- **プールに置く指値** (`pnl_quote`): 外したときに残っていた約定だけを数える。今すぐ作れる型
- **残る型** (`keep_pnl_quote`): 値段が戻っても約定が残る指値だった場合。上限の目安

## 使い方

```bash
uv run python -m tbf.wickladder check                     # 設定のプールが読めるか確認
uv run python -m tbf.wickladder backfill --blocks 50000   # 直近をさかのぼって仮想売買 (すぐ結果を見たいとき)
uv run python -m tbf.wickladder run                       # 監視開始 (Ctrl-C で停止)
uv run python -m tbf.wickladder report --hours 168        # 集計
```

設定は `wickladder.toml`、記録は `data/wickladder.csv` (`backfill` は `data/wickladder_backfill.csv`)。
`--config` / `--csv` か、環境変数 `WICKLADDER_CONFIG` / `WICKLADDER_CSV` で場所を変えられます。
RPC は環境変数 `ARB_RPC_<CHAIN>` で上書きします。`--pair <名前>` で組を絞り、`--set offset_pct=0.02` で値を上書きできます。

## 銘柄と幅を変える

`wickladder.toml` を書き換えるだけです。`run` は書き換わったのに気付いて、**止めずに読み直します** (次の読み込みの前、12 秒以内)。

- **組を足す**: `[[pairs]]` を足す。`thin` (指値を置く薄いプール) と `ref` (基準の厚いプール) は、どちらも Uniswap V3 型
  (PancakeSwap V3・Aerodrome Slipstream も可) で、同じトークンの組であること。`quote` はクオート側のトークン
- **組を止める**: `enabled = false` を書く (消しても同じ)
- **幅・距離・額を変える**: 全体は `[params]`、組ごとは `params = { ... }`
- **置き方を何通りも並べる**: `variants`。同じ組のスワップを 1 回読んで、置き方ごとに別々に記録します。記録の名前は「組/置き方」

```toml
# ファイルの先頭 ([params] より前) に書くと、全部の組の既定になる
variants = [
  { name = "d2", offset_pct = 0.02 },
  { name = "d3", offset_pct = 0.03 },
]

[[pairs]]
name = "XAUT-USDT-0.3"
...
params = { order_amount = 5000 }                       # この組だけ額を変える
variants = [ { name = "deep", offset_pct = 0.07 } ]    # この組だけ置き方を差し替える
```

読み直したときの動き:

- 足した組は、その時のブロックから読み始めます (さかのぼりません)
- パラメータを変えた置き方・消した置き方は、持っていた約定があれば今の値段で外して記録してから畳みます
- 書き間違いで読めないときは、ログに出して前の設定のまま続けます

## VPS で動かし続ける

`deploy/services/wickladder.service` にあるので、**main に入ればサーバーで自動で起動し、Grafana に出ます**
(`docs/vps.md` の「常駐の道具」)。チェーンを読むだけで鍵は要りません。動かしたくないサーバーでは
`sudo SERVICES_OFF="wickladder" bash /opt/trade-bot-factory/deploy/setup-bot-server.sh`。

設定と記録は `/var/lib/trade-bot-wickladder/` に置きます。repo の `wickladder.toml` を VPS で書き換えると、
git の自動更新とぶつかって元に戻るためです。初回の起動で、repo のひな形がそこへ写されます
(写したあとは、repo のひな形を変えてもサーバーの設定は変わりません)。RPC を差し替えるときは `/etc/trade-bot/wickladder.env`。

```bash
journalctl -u wickladder -f                                    # ログ
sudo -u tradebot nano /var/lib/trade-bot-wickladder/wickladder.toml   # 銘柄や幅を変える (保存すると読み直す)
cd /opt/trade-bot-factory && sudo -u tradebot python3 -m tbf.wickladder report --hours 168 \
  --config /var/lib/trade-bot-wickladder/wickladder.toml --csv /var/lib/trade-bot-wickladder/wickladder.csv
```

お金は動いていないので、止めても手仕舞いは要りません。

### Grafana で見る

`127.0.0.1:8790/metrics` に数字を出し、Grafana の「wickladder」のページに出ます。上の「wickladder の組」で組を絞れます。

- 動いているか、チェーンを最後に読んでからの経過、回収待ちの数、エラー
- 置き方ごとの損益の累計 (プールに置く指値 / 残る型。ガス代の見積もりを引いた後)
- 注文に触れた回数 (filled / bounced)、基準と薄いプールの値段と置いている注文の端
- 置き方ごとの成績の表

損益と回数は CSV と同じ累計で、再起動しても起動時に CSV から読み直して続きになります。いま設定にある置き方だけを出します。
期間を区切った集計は `report` を使います。アラートは、10 分以上チェーンを読めていないときと、設定を読み直せなかったとき。

## 結果の読み方

`report` は組ごとに次を出します。

- **注文に触れた回数**: ヒゲが注文まで届いた回数
- **値段の戻り**: 同じブロックで戻った / 後のブロックで戻った / 回収まで戻らなかった。
  「同じブロック」が多いなら、他の bot が同じブロックの中で戻していて、プールに置く指値では取れません
- **プールに置く指値 / 残る型** の損益の合計
- **置き直しの回数** と、ガス代の見積もり (設定に `gas_per_tx` があるとき)。置き直し 1 回を tx 4 本 (上下 2 本を外す + 置く)、
  触れた 1 回を tx 2 本 (外す + 手仕舞い) と数えます。置き直しの回数は `data/wickladder_placements.csv` に残ります

CSV の `center` は注文を置いたときに見えていた基準の値段、`ref_at_touch` は触れた瞬間の本当の基準の値段です。
この 2 つが離れている回は、薄いプールだけでなく相場そのものが動いていて、指値は負けやすくなります。

## 入れてある組 (ひな形)

片側 1,000 ドル相当。置き方は基準から 2% / 3% / 4% の 3 通りで、基準が 2% 動いたら置き直します。
2026-12-09 に 180 日ぶんで比べ、この範囲が安定していました (1% は普通の値動きで約定してガス代負け、
5% より深いと 1〜5 回の運だのみ)。

- Ethereum の金トークン: XAUt/USDT 0.3%、PAXG/USDT 0.05%、PAXG/USDC 0.3%
- Ethereum の rETH/WETH 0.3% (置き方は 1% / 2% / 3%)
- Base: weETH/WETH と wstETH/WETH (Aerodrome)、PAXG/USDC (PancakeSwap)、USDT/USDC (置き方は 0.3% / 0.5% / 1%)

Aerodrome のプールは、チェーンから読んだ手数料が 0.01% と出ます (動的な手数料の可能性があり、未確認)。

## 入っていないもの

- **ガス代は損益に入っていません**。`report` が別に見積もりを出します。`gas_per_tx` は設定した日のガス価格で決めた固定値で、
  相場が荒れてガス価格が跳ねたぶんは入りません
- **自分の注文があることで変わる他人の動き**。実際に置くと、ルーターが自分の注文を経路に入れたり、
  他の bot が狙ったりします。ここは本物の注文を出さない限り分かりません
- ティック間隔への丸め、手仕舞いで基準のプールの値段が動くぶん (`unwind_cost_pct` で一律に見ています)
- 既存の流動性との分け合いは、触れたスワップの量から逆算した近似です
