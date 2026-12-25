# 運用: 更新する・監視する

bot は VPS で動きます (設置と更新の手順は [vps.md](vps.md))。自動更新を有効にしていれば、PR を main にマージすると
サーバーが 5 分以内に取りに来て、**paper → live** の順に入れ替えます。新しい版が動かなければ自動で直前の版に戻します。
文書 (`*.md`)・`.claude/`・`.github/`・`docs/` だけの変更では更新は動きません。

```
 PR  ── CI (ci.yml): pytest / bot の読み込み・価格の取得元・live 対応チェック (check_bots.py)
  │
  ▼ main にマージ
 サーバー (deploy/auto-update.sh → setup-bot-server.sh)
 1 取り込み   main の新しい版を取る
 2 チェック   bot の読み込み、外れる bot・消える銘柄に持ち高が残っていないか   ← live は止める
 3 再起動     未適用の migration を当てて起動 (paper → live の順)
 4 確認       /healthz で「新しい build の tick が完了した」ことを確認 (最大 3 分)
 5 戻す       4 が失敗したら直前の版に戻して再起動。その版は二度試さない
```

**サーバーは CI を待ちません。** main に入った時点で更新するので、CI が通ってからマージしてください。

## 何で守っているか

| 心配 | 対策 |
|---|---|
| 更新中に tick を取りこぼす | 再起動は tick の合間。止まるのは数秒で、次の分の tick に間に合う |
| 同じ足で二重発注 | 足ごとの処理権 (`claim_candle`) と口座の版番号 (`account_version`) で、同じ足の発注・口座の上書きは起きない |
| 新しい版がサーバーでだけ壊れる | 4 で新 build の tick 完了を確認し、だめなら 5 で直前の版に戻す |
| 1 つの bot のバグで全体が止まる | bot ごとに例外を捕まえて他の bot は動き続ける (エラーはイベント記録 + 通知)。`/healthz` の `last_tick_errors` と `/metrics` の `tbf_bot_errors_1h` にも出る |
| migration で旧版が壊れる | 戻したときに旧版が新しいスキーマの上で動くので、追加 (CREATE / ADD COLUMN) だけ。`tests/test_migrations.py` が DROP / RENAME / UPDATE / DELETE を落とす |
| bot を消したらポジションが放置される | 2 のチェックが DB を見て止める (live)。更新後も `/metrics` の `tbf_unmanaged_position_qty` と日次通知で知らせる |
| paper で壊れたものが live に行く | paper で新しい版の動作を確認できなければ live には進まない。**人の承認を挟む仕組みは無い** (挟みたいなら自動更新を使わず手動で更新する) |
| サーバーごと落ちる | サーバーは 1 台なので、落ちたら全部止まる。`HEARTBEAT_URL` に tick のたびに ping し、外のサービスで「来なくなった」ことを検知する |

## 外から見張る (`HEARTBEAT_URL`)

`/etc/trade-bot/<mode>.env` に `HEARTBEAT_URL` を書くと、tick が完了するたびにその URL を GET します。
Healthchecks.io (OSS・セルフホスト可) などの ping URL を入れると、「tick が止まった」「サーバーごと落ちた」を
外から検知できます (サーバーの中からは、自分が落ちたことを通知できないため)。**live を動かすなら必ず設定してください。**

## bot を変えるときのルール

- **追加**: そのまま PR → マージ。最初の tick で `capital` の口座が作られる
- **パラメータ・ロジックの変更**: そのままでよい。持ち高と `ctx.state` は引き継がれる
- **削除 / `deploy` から外す / instruments の別名を変える・消す**:
  持ち高があると誰も管理しなくなるので、**マージ前に** 今動いている版で手仕舞う
  ```bash
  curl -X POST -H "Authorization: Bearer $ADMIN_TOKEN" "http://127.0.0.1:8788/api/bots/<id>/halt?flatten=true"   # サーバーの中で。live は 8788、paper は 8787
  ```
  忘れても live は更新前のチェックが止めます (paper は警告のみ)。取引所側で処理済みなら `ALLOW_UNMANAGED` で通せます (`vps.md`)
- **migration**: 追加だけ。列を消す・名前を変えるときは「新しい列を追加して更新 → 次のリリースで古い列を消す」の 2 回に分け、
  2 回目のファイルに `-- tbf:allow-breaking` と理由を書く

## x2_multicoin を本番に出すには (未対応)

`bots/x2_multicoin` (Hyperliquid 先物 4 銘柄のマーケットメイク) は `deploy=["paper"]` で止めてあります。
`"live"` を足すと `scripts/check_bots.py` (CI) とサーバーの起動前チェックで止まり、**他の bot の更新も止まります**。
足りないのは発注の仕組みで、設定ではありません。

| 足りないもの | 中身 |
|---|---|
| Hyperliquid の発注 | `/exchange` への署名つきリクエスト (EIP-712 / secp256k1 / msgpack)。標準ライブラリに無いので、実装を同梱するか依存を足す判断が要る |
| 指値を板に置き続ける処理 | 5 分ごとに「前の気配を取り消す → 新しい気配を post-only で置く」。いまの本番ブローカーは成行を 1 回出して終わり |
| 約定の照合 | 置いた指値がどれだけ約定したかを取引所に聞いて口座 (DB) に反映する。部分約定・取り消しの失敗・tick の遅れの扱いも |
| 刻みと最小数量 | 銘柄ごとの数量の桁 (`szDecimals`: ETH 4 / SOL 2 / LINK 1 / AVAX 2) と値段の有効桁 (5 桁) への丸め、最小注文 10 USD |
| 鍵 | `/etc/trade-bot/live.env` に Hyperliquid の API ウォレット (出金できない鍵) を書く。書くのは人間 |
| `LIVE_SUPPORTED` | 上がそろってから `("hyperliquid", "perp")` を足す。`tbf/worker/runner.py` の「気配の本番発注は未実装」の歯止めも同時に外す |

歯止めは二重です: 事前のチェック (`live_errors`) と、live で気配を受け取ったときのエラー (`run_bot`)。
大きさ (資金 1000 USD・1 銘柄 200 USD まで・日次 4% で停止) は本番を想定した値を bot に書いてあるので、
発注がそろえば `deploy` に `"live"` を足すだけで同じ設定で動きます。足すのは人間の指示があったときだけ。

## 手動の操作

版を戻す・止める・バックアップを取る手順は [vps.md](vps.md) (「更新する・戻す」「バックアップ」) と README の「止める」。
DB (sqlite) をバックアップから戻すと、その後の約定記録も消えます (取引所側の実際の持ち高とずれる) ので、live では最後の手段です。

## 監視のエンドポイント

| | 認証 | |
|---|---|---|
| `GET /healthz` | なし | `{"ok", "build", "last_tick_build", "age_sec", "bots", "last_tick_errors"}`。tick が 3 分以上完了していなければ 503 |
| `GET /metrics` | `ADMIN_TOKEN` | Prometheus 形式 |
| `GET /` `GET /api/...` | `ADMIN_TOKEN` | 既存のダッシュボードと API (README) |

主なメトリクス (すべて `mode` ラベル付き):

| | |
|---|---|
| `tbf_heartbeat_age_seconds` / `tbf_last_tick_errors` / `tbf_last_tick_duration_seconds` | 毎分の tick の状態 |
| `tbf_build_info{build}` | 動いている commit |
| `tbf_bot_equity_usd` / `tbf_bot_return_ratio` / `tbf_bot_daily_return_ratio` / `tbf_bot_drawdown_ratio` | 成績 (最後に取れた価格で評価) |
| `tbf_bot_running` / `tbf_bot_consecutive_losses` / `tbf_bot_errors_1h` | 状態 |
| `tbf_bot_position_qty{instrument}` | 持ち高 |
| `tbf_bot_last_candle_timestamp_seconds` / `tbf_bot_timeframe_seconds` | 戦略が新しい足で動いているか |
| `tbf_unmanaged_position_qty{bot,instrument}` | `deploy` から外れた bot に残った持ち高 |
| `tbf_last_tick_lag_seconds` | tick の予定時刻から実際に動き出すまでの遅れ |
| `tbf_bot_exec_delay_seconds{stat=avg\|p95\|max}` / `tbf_bot_exec_gap_bps` / `tbf_bot_exec_gap_usd_30d` | 約定の質 (下記) |

## 毎分の tick で足りているか (約定の質)

判断は毎分の tick で動くので、足が確定してから発注するまでに遅れがあります (次の分を待つ時間 + 取引所との通信)。
それが成績にどれだけ効いているかを、戦略の判断による約定ごとに記録しています (停止時の手仕舞いなどは除く)。

| | 意味 |
|---|---|
| **発注まで** (`delay`) | 判断に使った足が確定してから発注するまでの秒数 |
| **対バックテスト** (`gap_bps`) | 実際の約定価格と、バックテストが仮定する約定価格 (確定足の終値 ≒ 次の足の始値 + 同じスリッページ) の差。約定代金で加重、**+ は不利** |
| `gap_usd` | その差を金額にしたもの (バックテストより何ドル不利だったか) |

- paper の約定は「発注時点の価格 + 想定スリッページ」なので、`gap_bps` はほぼ **遅れの間に動いた値段** です。
  live では実際のスリッページとの差も含みます
- 1 回ごとの値は上下にばらつくので、**30 日の平均** を見ます。0 付近なら遅れは効いていません。
  手数料 1 回分 (Binance 現物 10bps) に近い・超えるなら、毎分より速く動かす仕組みを検討する目安です
  (Prometheus のアラート `ExecutionGapHigh`)
- 見る場所: `/api/bots` の `execution`、日次レポート、Grafana の「足の確定から発注まで」「約定価格とバックテストの想定の差」(「Bot 個別」のページ)

## Grafana (`deploy/monitoring/`)

Prometheus (収集・保存) + Grafana (ダッシュボード) を bot と同じサーバーに docker compose で置きます。
手順は [vps.md](vps.md) の「Grafana で見る」。どちらも `127.0.0.1` にだけ公開します。

- Grafana: ダッシュボードが自動で入る (一覧・bot 個別・道具ごと・監視の状態。`docs/vps.md`)。
  資産・リターン・ドローダウン・持ち高・連敗数・停止中の bot・エラー・管理外の持ち高・tick の遅れ・動いている build
  - いちばん下の行「外からの通知で動く bot」: 届いた通知 (件数・最後からの経過・一覧)、見張り中の銘柄と残り時間・見た日足の本数、
    買わなかった理由。出どころは `/metrics` の `tbf_bot_signals_24h`・`tbf_signal_timestamp_seconds`・
    `tbf_bot_watch_started_timestamp_seconds`・`tbf_bot_watch_ends_timestamp_seconds`・`tbf_bot_skip_timestamp_seconds`
- Prometheus の `/alerts`: `prometheus/alerts.yml` のアラート (tick 停止・bot 停止・エラー多発・戦略の遅れ・管理外の持ち高)。
  通知は飛ばないので、止まったことの検知は `HEARTBEAT_URL` と bot 自身の Webhook 通知に頼ります

### この先の拡張

- **Alertmanager**: `alerts.yml` のアラートを Discord / Slack に飛ばす
- **ログ**: journald のログを Loki に送ると、Grafana でエラーのスタックトレースまで追える
- **アビトラのサーバー**: `tbf.arb` に `/metrics` を足せば同じ Prometheus / Grafana に載る
- **出先から見る**: Tailscale (`vps.md` の「出先から見る」)
