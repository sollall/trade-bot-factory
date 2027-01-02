# Paradex の離した指値 + Hyperliquid のヘッジ (gap-paradex)

Paradex の無期限先物に、Hyperliquid の値段から 5% 離した指値を両側に置いておき、Paradex だけ値段が走って刺さったら、
Hyperliquid で反対売買 (ヘッジ) して値段の差を持ち、Paradex が戻ったところで閉じます。
**いまは paper だけです** (公開データで仮想売買。注文は出さない。鍵も不要)。VPS では既存の常駐サービスで動き、Grafana の「Bot 一覧」の paper と「価格差 bot (paper)」に成績を出します。手元でも `uv run` で同じものが動きます。
live に切り替えられる形にしてあります (下の「live にするには」)。

## 範囲の変化

- 合意仕様 (`docs/strategy-reviews/sr-20261221-paradex-gap.md` の「合意仕様」) は **記録・再生・集計だけ** (調査リポジトリのスクリプト、
  本体リポジトリは変えない) で、戦略は保留でした。
- そのあと **オーナーの依頼** (「live に切り替えられるように paper を作っておきたい」) で、本体リポジトリに常駐の paper を足したのがこれです。
  入口・出口・費用・取得の数え方は合意仕様の再生 (調査リポジトリの `pdx_gap_replay.py`) に合わせました。
  合意仕様の「判定の決まり」(60 日・事例の数など) を満たしたわけではなく、採否の判断はこれとは別です。
- Paradex の WebSocket の解読 (SBE バイナリ) と銘柄の対応は、調査リポジトリの `pdx_gap_record.mjs`・`pdx_gap_replay.py` から写しました。

- **2027-01-02 にヘッジ先を Binance から Hyperliquid に替えました** (オーナーの決定)。日本の居住者は binance.com を使えず、Binance でヘッジする版は
  成績が良くても live にできないためです。基準の値段・銘柄・片側の額も変わったので、それより前の成績とはつなげて比べられません。

## 仕組み

```
 対象: Paradex の perp のうち、Hyperliquid の標準の perp に名前が対応する銘柄 (2027-01-02 で 31)。株などの別枠 (HIP-3) は入れない。
       マークの比が 10% 以上ずれる組は自動で外す
 入口: 5 秒ごとの格子 g で、g より前に受け取った Hyperliquid の板の仲値 B から
       買い B×0.95 (刻みで切り下げ)・売り B×1.05 (切り上げ) に、片側 1,000 USD (全体で 30,000 USD まで)
 刺さったら: その銘柄の入口を両側とも取り消す (約定の時刻から 500ms で効く)。閉じ終わるまでその銘柄は止める
 ヘッジ: Paradex の持ち高と反対の持ち高になるよう、Hyperliquid で成行 (約定の時刻の 1 秒後)
 出口: 最初の約定の 1 秒後から、5 秒ごとに B ちょうどに反対向きの post-only の指値。閉じた分だけヘッジを解く
 24 時間で閉じきれない分: 印を付けて指値を続ける (設定で「Paradex の板を食って閉じる」にもできる)
 費用: Paradex maker 0.005% / taker 0.045%、Hyperliquid taker 0.045%、両側の資金調達
```

取得割合 (入口 50%・出口 50%)・距離・遅れは合意仕様の主評価のままです。基準が約定値でなく板の仲値なのは、約定がまばらな銘柄で値段が古くなり、指値を置けなくなるのを避けるためです。戦略 (`tbf/pdxgap/strategy.py`) は注文を
Broker (`tbf/pdxgap/broker.py`) にだけ頼みます。paper は `PaperBroker`、live は `LiveBroker` (未実装) で、戦略のコードは同じものが動きます。

## paper の約定の決めごと

| 項目 | 決めごと |
|---|---|
| 時計 | 遅れは取引所の約定の時刻 (createdAt) から測る。新しいデータは、入れる前に予定の用事 (置き直し・ヘッジ) をその受信時刻まで進めるので、ループが遅れても予定時刻より後の値は使わない |
| 遅れ | 置く・置き直す・取り消すは 500ms 後に効く (その間の約定は入る)。ヘッジは約定の 1 秒後 |
| 置き直し | 向き・値段・数量が同じなら出し直さない。同じ値段なら指値はそのままで数量だけ直す |
| 取得 | Paradex の通常約定 (FILL) が自分の値段を厳密に通過した量 × 取得割合 (入口 `entry_fill_fraction`・出口 `exit_fill_fraction`、既定 0.5)。数量の刻みで切り下げ、指値の残りまで (部分約定あり) |
| 先客 | 指値が効いた時点の RPI なしの板で、同じ側の同値・より良い値段の量 (`ahead_scope = "same_price"` なら同値だけ)。**記録するだけで取得からは引かない** (report に中央値を出す) |
| 数えない約定 | RPI・清算・ブロックなど FILL 以外、同値、向きが逆、同じ約定 ID の 2 回目 |
| 欠損中 | 約定のチャンネルが切れている間 (切断からつなぎ直しの購読が終わるまで) と、板が欠けている間 (連番の欠け・つなぎ直し直後) は、新規の約定を作らない。約定のチャンネルの欠損区間は `gaps.jsonl` に残す |
| 全体の上限 | `max_open_usd` を約定のたびに見る。届いたら全銘柄の入口を取り消し、超える分の入口の約定は作らない (既定は実質上限なし。合意仕様には無い) |
| post-only | 入口も出口も post-only。効く時点の板で即約定する値段なら置かずに次の 5 秒を待つ |
| ヘッジ | 予定時刻までに受け取った Hyperliquid の板 (片側 5 段) を良い値段から順に食う。足りない分 (`hedge_book_short`) と、板が無いか 5 秒より古いときは、1 秒後に取り直す。最小の注文額 10 USD を下回ったヘッジは `hedge_below_min` で数えるだけ |
| 遅れて届いた約定 | 取り消し・約定で閉じた指値も 60 秒は覚えておき、約定の時刻が効いていた間なら数える (`late_fills`)。取得が閉じたあとに届いた出口の約定は数えない (`orphan_fills`)。どちらも数と額を report に出す |
| 板を食う | `after_max_hold = "market"` のときだけ。RPI なしの板を、マーク ± `price_bands_width` の内側だけ食う (taker) |
| Hyperliquid の資金調達 | 1 時間ごと。マークと率を 60 秒ごとに取り、時刻をまたいだら、**前に取った行**の率と mark、そのときのヘッジの量で精算する。前の行が 2 分より古いと率が分からないので、回数を数えて印 `bn_funding_rate_unknown` を付ける (損益には入れない) |

### Binance との比較

Binance は売買に使いませんが、ヘッジのたびに「同じ量を同じ時刻に Binance の最良気配でヘッジしていたら」の値段も記録します。
`report` の「同じヘッジを Binance でしていたら」がその差です。プラスが大きければ、Paradex が走った瞬間に Hyperliquid も一緒に動いていて、取りにくいという意味です。
Binance 側は最良気配の数量を見ていないので、少し Binance に有利な比べ方です。Binance の配信が切れても、比較が欠けるだけで bot は続きます。

コードの欄の名前 `bn_*` は「ヘッジ先」の意味で、中身は Hyperliquid です (gap-aster・gap-hyperliquid と共用のため)。

## VPS で動かす (main に入れば自動)

`deploy/services/gap-paradex.service` があるので、**main に入るとサーバーで自動で起動します** (`docs/vps.md` の「常駐の道具」)。
paper なので鍵は要りません。動かしたくないサーバーでは `sudo SERVICES_OFF="gap-paradex" bash /opt/trade-bot-factory/deploy/setup-bot-server.sh`。

- python は venv (`/opt/trade-bot-venv/bin/python`。`websockets` が入っているのはこちら)
- 設定と状態は、前の名前 (pdxgap) の場所 `/var/lib/trade-bot-pdxgap/hl/` を使い続ける。1 つ上の `/var/lib/trade-bot-pdxgap/` にあるのは Binance でヘッジしていた頃の設定と記録で、もう使わない (消していない)
- 設定は (初回だけ repo の `gap-paradex.toml` を写す。写したあとは repo のひな形を変えてもサーバーの設定は変わらない)
- 数字は `127.0.0.1:8792/metrics`。入れ替える前のチェックは `python -m tbf.pdxgap config` (通信しない)
- お金は動いていないので、止めても手仕舞いは要りません

```bash
journalctl -u gap-paradex -f
cd /opt/trade-bot-factory && sudo -u tradebot /opt/trade-bot-venv/bin/python -m tbf.pdxgap report --hours 24 \
  --state /var/lib/trade-bot-pdxgap/hl/state.json
sudo -u tradebot nano /var/lib/trade-bot-pdxgap/hl/pdxgap.toml && sudo systemctl restart gap-paradex   # 設定を変える
```

### paper の仮想元本と成績

「Bot 一覧」で mode を paper にすると他の bot と比較できます。名前を押すと「価格差 bot (paper)」が gap-paradex を選んだ状態で開きます。公開配信を受ける既存の `gap-paradex.service` が共通の `tbf_bot_*` を出します。新たなプロセスの起動や毎分の worker への登録は不要です。

- **仮想元本 1,000 USD はリターンの比較用**です。片側の指値上限も 1,000 USD です。証拠金・清算を再現していないため、この元本で実際に同額を発注できるかは判断できません。損失率は 100% を超えることがあります。
- 評価額は元本に累計の実現損益と全保有の未決済損益を足します。未決済分には両脚の約定代金、計上済みの手数料と資金調達、Paradex のマークと Hyperliquid の最良気配の中値を使います。今後の決済費用や滑りは含みません。持ち高は両脚で 1 銘柄と数えます。
- Paradex のマークが 120 秒を超えた場合、Hyperliquid の気配が `max_ref_age_sec` (既定 10 秒) を超えた場合など、1 銘柄でも値段が揃わない間は口座の評価額・リターン・現在の DD を空欄にします。ただし、待っても評価できない保有は評価から外し、件数を「評価外の保有」に出します。ヘッジ価格が不明な保有 (決済後も通算に入れない) と、持ったまま Paradex の一覧から消えた銘柄 (上場廃止) です。上場廃止の銘柄は購読もしません。決済はできないので、保有には残ります。
- 累計リターンは元本からの増減を元本で割った値です。24 時間・7 日・30 日のリターンは Prometheus 上の期間両端の評価額の差を同じ元本で割ります。追加前の時点を含むなど、両端の記録が揃わない期間は空欄です。
- DD は元本と計測以降の評価額の最高値からの下落率です。既定 5 秒の指値更新時と約定等の状態保存時に観測し、最高値と最大 DD を `state.json` の `paper_account` に保存します。「価格差 bot」は下落幅を正の比率で表示し、一覧の 30 日最大 DD は Prometheus の収集値を使います。観測の間の変動は含みません。
- Hyperliquid に替えたときに元本 1,000 USD から数え直しています。Grafana の期間別リターンと 30 日最大 DD は、切り替えから 30 日たつまで Binance の頃の値が混ざります。再開時は新しい価格で評価し直します。`report` の口座欄は期間指定にかかわらず保存時点の累計です。
- 稼働表示は全配信の接続・最終受信 (60 秒以内) と口座更新の鮮度を使います。直近 1 時間のエラーは起動後の解読失敗、REST 取得失敗、ヘッジ失敗の増分を収集時点で数えます。

### Grafana で見る

「価格差 bot (paper)」の比較表の直下に、`gap-paradex`・`gap-hyperliquid`・`gap-aster` の主口座 (±5%) の保有が並びます。上でどの bot を選んでも、3 つの bot をまとめて確認できます。表は bot・銘柄ごとに 1 行で、指値側とヘッジ側の枚数は正が買い、負が売りです。どちらかの枚数が 0 なら「片側のみ」と表示します。ポジションごとの含み損益は両側の合計です。「残りの乖離」は、閉じられるまでにあとどれだけヘッジ先の基準に近づく必要があるかで、建てたときは約 5%、縮みきると 0% 以下です。マーク価格で測ったものと、閉じる側の最良気配で測ったもの (板) を並べます。含み損益はマーク価格で計算するので、「板」が大きく残る間はその額では今すぐ閉じられません。評価額の集計から外れた保有も含みます。両側の単位が違うことがあるため、単純に枚数を足してもヘッジの過不足は分かりません。

上の選択欄や表の bot 名で個別の表示を切り替えます。±5% の口座ごとに、成績、稼働状況、注文、両脚の持ち高と次の 3 つの表示を確認できます。

- **指値に近い順**。入口指値と同じ側の最良気配 (買いなら最良買い、売りなら最良売り) がある銘柄から、距離の小さい 6 銘柄を表示します。「あと」は現在の買い・売りのうち近い側の距離、「30分最小」は直近 30 分に両側で観測した最小値です。
- **終わったポジション**。選んだ bot で両側とも閉じ終わった直近 30 件の、in と exit の時刻・価格 (指値側の平均) と損益 (ヘッジ・手数料・資金調達込み) です。「集計」が除外のものは、資産と実現損益に入っていません。
- **5 分ごとの最短距離**。直近 1 時間で指値に最も近づいた 6 銘柄を固定し、各時刻までの 5 分間の最小値を色で示します。今の上位とは異なることがあります。オレンジは 0.25% 未満、黄は 0.25% 以上 1% 未満、青は 1% 以上 2% 未満、グレーは 2% 以上です。

距離は共通の `gap_paper_order_distance_bps` (bot・銘柄・売買方向別) を 100 で割った % 表示です。
売買対象外の銘柄、ヘッジ先の基準値が古い銘柄、決済の指値は含みません。気配が指値に届いたり通り過ぎたりした場合は 0% と表示します。
Prometheus が 1 分ごとに収集した値なので、観測の間の動きは含みません。新しい距離の履歴は共通メトリクスの収集開始から蓄積され、観測値のない区間は空白です。

従来の pdxgap の URL は「Paradex 詳細」として残しています。約定の有無はこのページの「できごと」で確認できます。

- 動いているか、つながっている接続の数、いちばん古い接続の最後の受信からの経過、つなぎ直し・解読エラー・板の連番の欠け (1 時間)
- 置いている指値の数、持ち高の額、閉じた取得の数、実現・未実現の損益
- できごと (約定・ヘッジ・post-only の拒否・欠損中の通過・板の欠け・全体の上限) の 1 時間ごとの数
- 閉じていない取得の持ち高 (Paradex・Hyperliquid)・未実現・経過と、付いた印

アラートは、どれかの接続から 5 分何も来ていないとき (`PdxgapFeedStale`) と、止まっているとき (共通の `ServiceDown`)。

数字の名前 (`pdxgap_*`)。入口指値のない銘柄も含む Hyperliquid との価格差は、引き続き以下のメトリクスで確認できます。

| 名前 | 中身 |
|---|---|
| `pdxgap_market_gap_bps{market,kind}` | Paradex の最良買い (`best_bid`)・最良売り (`best_ask`)・最後の通常約定 (`last_trade`、1 分以内) の、Hyperliquid の板の仲値 (Paradex の単位) からの差 (bps) |
| `pdxgap_market_gap_max_bps{market,dir}` | 直近 1 分の最大の差。`up` = 最良買いか約定が Hyperliquid より上 (売りの指値の側)、`down` = 最良売りか約定が下 (買いの指値の側、負) |
| `pdxgap_order_distance_bps{market,side}` | 置いている入口の指値まで、あとどれだけ動けば届くか (bps) |
| `pdxgap_feed_*` | 接続ごとのつながり・最後の受信・つなぎ直し・解読エラー |
| `pdxgap_open_orders`・`pdxgap_open_usd`・`pdxgap_position`・`pdxgap_realized_pnl_usd`・`pdxgap_unrealized_pnl_usd`・`pdxgap_episodes_closed_total`・`pdxgap_episode_flag` | 指値・持ち高・損益・印 |
| `pdxgap_events_total{event}` | 数えているできごと (起動してから) |

## 手元で動かす

```bash
uv sync
uv run python -m tbf.pdxgap check               # 公開 API と WebSocket が読めるか (30 秒読む。状態は書かない)
uv run python -m tbf.pdxgap run                 # 動かす (Ctrl-C で止める)
uv run python -m tbf.pdxgap report --hours 24   # 集計
uv run python -m tbf.pdxgap config              # 設定が読めるかだけ (通信しない)
```

ずっと動かすなら、別の端末か `nohup` で:

```bash
mkdir -p data/pdxgap && nohup uv run python -m tbf.pdxgap run > data/pdxgap/run.log 2>&1 &
kill -TERM <pid>      # 止める (状態を書いてから終わる)
```

- 設定は `gap-paradex.toml` (`--config` か `PDXGAP_CONFIG`)。run は起動のときに読むだけなので、書き換えたら再起動します。
- 状態は `data/pdxgap/state.json` (`--state` か `PDXGAP_STATE`。`data/` は Git の管理外)。同じ場所に
  `episodes.jsonl` (閉じ終わった取得 1 件 1 行)、`fills.jsonl` (約定 1 件 1 行。記録だけ)、`gaps.jsonl` (約定のチャンネルの欠損区間) を書きます。
  同じ状態のファイルで 2 つ同時には動きません (`state.json.lock`)。
- `--metrics-port <番号>` で `127.0.0.1:<番号>/metrics` に数字を出します。手元で VPS と同時に動かしても、状態は別々 (それぞれの `state.json`)。
- 受信の処理 (戦略の側) で例外が出たとき、つなぎ直せない状態が 10 分続いたときは、状態を書いてからプロセスごと止まります (終了コード 1)。
  黙って止まったまま動き続けることはありません。

止めても、持ち高・損益・資金調達は状態に残り、次の起動で続きから数えます。paper の指値は止めた時点で消え、起動して最初の 5 秒で置き直します。

- 止まっている間の約定は数えません (見ていないので)。結果を待っていたヘッジは、起動したときに持ち高から出し直します (印 `restart_pending_hedge_dropped`)。
- 閉じた取得は、状態に書いてから `episodes.jsonl` に足します。足す前に落ちたら、次の起動で足し直します (ID で二重に足さない。report も ID で重複を除く)。
  `fills.jsonl` は約定のたびにすぐ足すので、状態を書く前に落ちた約定が `fills.jsonl` にだけ残ることはあります (集計には使っていません)。

### 出てくる印

| 印 | 意味 |
|---|---|
| `hedge_retried` | Hyperliquid の板が無い・足りなくてヘッジを取り直した |
| `max_hold` | `max_hold_hours` で閉じきれなかった |
| `late_fill` | 取り消しが効いたあとに届いた約定を含む (約定の時刻は効いていた間) |
| `trade_gap_while_open` | 持ち高がある間に約定のチャンネルが切れた (出口の約定を見落としたかもしれない) |
| `pdx_funding_unknown_at_entry` | 刺さったときに Paradex の funding index がまだ来ていなかった (資金調達を少なめに数える) |
| `bn_funding_rate_unknown` | Hyperliquid の精算の率が分からなかった (回数は `bn_funding_unknown`) |
| `bn_funding_position_changed` | Hyperliquid の精算の前後でヘッジの量が変わった (精算の前に見た量で数える) |
| `restarted` / `restart_pending_hedge_dropped` | 途中で再起動した / 結果を待っていたヘッジを出し直した |

## 通信の量と決まり

- Paradex WebSocket: 銘柄ごとに 4 購読 (約定・RPI なしの板・資金調達・マーク)。31 銘柄で 124 購読を 1 接続 (1 接続 200 まで)
- Hyperliquid WebSocket: l2Book (fast) を 1 接続。板が動かなくても約 0.5 秒ごとに届く (2027-01-02 に確認)
- Binance WebSocket (比較用): bookTicker と aggTrade を 1 接続ずつ。bookTicker は 1 秒に数千件来るので、行はそのまま 10 秒ぶん持って、使うときだけ読む
- REST は直列: Paradex は 0.4 秒以上あける (銘柄一覧は起動と 1 時間ごと)。Hyperliquid は 1 秒 1 回以下 (マークと資金調達を 60 秒ごと)。Binance fapi は起動のときに exchangeInfo を 1 回だけ
- 切れたら 1 秒から倍々 (最大 60 秒) でつなぎ直す。60 秒何も来なければ切ってつなぎ直す。板の連番が欠けたら、その銘柄の板を購読し直す (10 秒に 1 回まで)
- 約定のチャンネルの欠けは、切断とつなぎ直しで見ている。約定のメッセージの連番 (`seq`) が銘柄ごとに 1 ずつ増えるかは確かめていない
  (2026-12-21 の 110 秒では全銘柄で約定 0 件だった) ので、連番では見ていない
- 新しく出た銘柄は、再起動するまで足しません (ログに出ます)

## live にするには

> **ヘッジ先が変わったので、下の Binance の項目は Hyperliquid に読み替えて調べ直しが要ります** (注文の署名、最小の注文額 10 USD、証拠金、流量制限、
> `cloid` での二重発注よけ)。担保はどちらも USDC になり、USDC と USDT の差は無くなります。
> Hyperliquid と Paradex を日本から使ってよいかは、規約の本文では確かめていません。live の前に人の確認が要ります。


いまの `mode = "live"` は起動を断ります (`config` も通りません)。作るのは `LiveBroker` (`tbf/pdxgap/broker.py`) で、
`PaperBroker` と同じメソッドを持たせれば戦略はそのまま動きます。**鍵はこのリポジトリには書きません。**

### 調べて分かったこと (2026-12-21、Paradex の公開の API 仕様 `GET /swagger/doc.json` と `GET /v1/system/config`)

- **Paradex の注文**: `POST /v1/orders`。必須は `market`・`side`・`type`・`size`・`price`・`instruction`・`signature`・`signature_timestamp`。
  `instruction` は `GTC` / `POST_ONLY` / `IOC` / `RPI`。`client_id` (64 文字まで) を付けられ、
  `GET /v1/orders/by_client_id/{client_id}` で読み直せる。`signature` は「アカウントの Paradex の秘密鍵で署名した `[r,s]`」。
  `recv_window` で古い注文を断らせられる。取り消しは `DELETE /v1/orders/{id}` か `.../by_client_id/{client_id}`、
  置き直しは `PUT /v1/orders/{id}` (値段・数量の変更。これにも署名が要る)。一括の作成・取り消し (`/v1/orders/batch`) もある。
- **Paradex の認証**: `POST /v1/auth` で JWT を取る。ヘッダーは `PARADEX-STARKNET-ACCOUNT`・`PARADEX-STARKNET-SIGNATURE`・
  `PARADEX-TIMESTAMP`・`PARADEX-SIGNATURE-EXPIRATION`。アカウントは Starknet (Paradex 専用のチェーン
  `PRIVATE_SN_PARACLEAR_MAINNET`) の上にあり、初回は `POST /v1/onboarding` が要る。サブキー (`/v1/account/keys/subkeys`) と
  トークンの IP 制限 (allowlist) がある。
- **書き込みが 5xx・時間切れのとき**: 仕様に「通ったかどうか分からない。`client_id` で読み直してから出し直す」とある。
  → 二重発注を避けるため、`client_id` を注文ごとに決めて**送る前に**状態に書く。
- **入金**: 担保は USDC。`system/config` の `bridged_tokens` に Ethereum の USDC のブリッジがある。
- **値幅制限**: 銘柄ごとに `price_bands_width` (BTC は 0.05 = マーク ± 5%) がある。入口はマークから約 5% 離れるので、
  入口の片側が値幅の外に出ることがある (2026-12-21 の check で BTC の売り側が +5.08%、80 秒の run で 45 回)。paper は置いて `entry_outside_band` を数える。
- **Binance のヘッジ**: `POST /fapi/v1/order` (`type=MARKET`、`newClientOrderId` を付ける)。署名は HMAC-SHA256 なので標準ライブラリで書ける。
  約定の結果は注文の応答 (`newOrderRespType=RESULT`) で取れる。

### live で決める・作ること (paper では見えていない)

- **値幅の外の指値**: 断られるのか、受け付けて置いたままになるのか未確認。断られるなら、入口をマーク ± `price_bands_width` の内側に
  丸めるか、その側は置かないか、を決める。断られた回数を数え、断られ続ける銘柄は止める。
- **Binance の最小注文額未満のヘッジの解消**: Binance には最小注文額 (`MIN_NOTIONAL`) がある。paper は数量の刻みだけで丸めていて、
  最小額は見ていない。出口で少しずつ閉じると、解くヘッジが最小額に届かず残る。最小額に届くまで解かずにためるか、
  `reduceOnly` の成行で丸ごと閉じるか (最小額の扱いが違うかは未確認)、を決める。持ち高が両方 0 にならないと取得が閉じない作りなので、残りの扱いが要る。
- **`PUT` (置き直し) の並び順**: paper は同じ値段なら並び順を保つとみなしているが、Paradex の `PUT /v1/orders/{id}` で
  値段・数量を変えたときに並び順が保たれるか (数量を減らすだけなら保たれる、などの決まり) は未確認。保たれないなら、同じ値段で数量だけ
  変わるときは出し直さない (数量の差は持ち高の上限内で許す) 方がよい。
- **取引所の確認を待つ状態管理**: paper は「出した → 500ms で効く」と決め打ちしている。live では、注文ごとに「送った (確認待ち)・
  置かれた・一部約定・取り消し待ち・閉じた・断られた」を持ち、確認が来るまで同じ注文を出し直さない、取り消しの確認が来るまで
  次の指値を出さない (両方が同時に効いて二重に約定しない)、時間切れなら `client_id` で読み直す、が要る。ヘッジも
  `newClientOrderId` で同じように。状態は送る前に書く (落ちても二重に出さない)。
- **Paradex の注文の署名の中身** (Starknet の型付きデータの形・ハッシュ (Poseidon / Pedersen)・Stark 曲線の ECDSA)。
  標準ライブラリだけで書くか、`paradex-py` (Starknet のライブラリに依存) を足すか。足すなら `pyproject.toml` のコメントの手順
  (`uv lock` と `requirements.txt` の書き出し) に従う。
- **Paradex のプロの手数料** (文書は maker 0.005% / taker 0.045%、API の設定 `fee_config` は maker 0 / taker 0.02%)。
- **約定の通知**: Paradex の非公開の WebSocket (`fills` / `orders`) の購読の仕方と、つなぎ直しで抜けた約定の読み直し (`GET /v1/fills`)。
- **約定の取り消し (trade bust)** と取引の停止が、非公開のチャンネルにどう出るか (公開データでは見えない)。
- **流量制限** (注文の作成・置き直しの 1 秒あたりの上限)。72 銘柄 × 両側を 5 秒ごとに置き直すと、値段が動けば 1 秒に 20〜30 件になる。
- **要る資金**: Paradex の注文の証拠金 (置いているだけの指値に要るか・相殺されるか)、Binance の証拠金率 (鍵が要るので見ていない)。
  片側 1 万 USD × 両側 × 72 銘柄の額面は 144 万 USD。live では `order_usd` と `max_open_usd` を人が決める。
- **Binance の先物の口座が使えるか** (口座の種類・地域)、動かす場所から fapi に届くか (`docs/market-data.md` に 403 / 451 の例)。
- 両取引所への入金の手順 (ブリッジ・送金の時間と費用)、USDC (Paradex) と USDT (Binance) の差。
- 落ちたときの扱い: Paradex に指値が残ったまま落ちると、見ていない間に刺さってもヘッジされない。
  起動したときに `GET /v1/orders` と `GET /v1/positions` で持ち高を読み直し、Binance の `positionRisk` と突き合わせる処理が要る。
  止めるときに全部取り消す (`DELETE /v1/orders`)、落ちても取り消させる仕組み (dead man's switch) があるかも未確認。

### live にする順番 (案)

1. 上の未確認を人が確かめる (署名のやり方と依存、値幅の外、最小注文額、`PUT` の並び順)
2. `LiveBroker` を書く: 注文ごとの状態 (確認待ちなど)・指値・取り消し・置き直し・成行 (Paradex)、成行 (Binance)、約定の受け取り、起動時の突き合わせ
3. 最初は銘柄を 1〜2 に絞り (`markets = [...]`)、`order_usd` を最小注文額の近くに下げて試す
4. `mode = "live"` は、人が明示的に決めたときだけ
