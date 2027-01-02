# 取引所ごとの価格差 bot (reyagap・nadogap・edgexgap・extendedgap)

取引所 1 つにつき 1 つの bot です。Hyperliquid の値段から離した指値をその取引所に置き、刺さったら Hyperliquid で反対売買 (ヘッジ) し、
値段が戻ったら取引所の指値で閉じます。**paper だけ**で、注文は出さず、鍵も要りません。

売買の決まり・記録・集計は [pdxgap](pdxgap.md) と同じコードです。違うのは下の表と「pdxgap と違うところ」だけです。

| bot | 取引所 | 距離 | 手数料 maker / taker (仮定) | 対応する銘柄 (2027-01-02) | 監視ポート |
|---|---|---:|---:|---:|---:|
| reyagap | Reya | ±0.5% | 0 / 0.03% | 20 | 8805 |
| nadogap | Nado | ±0.75% | 0.01% / 0.035% | 41 | 8806 |
| edgexgap | edgeX | ±1% | 0.04% / 0.045% | 105 (うち株・商品など 55) | 8807 |
| extendedgap | Extended | ±1% | 0 / 0.025% | 48 (うち株・商品など 16) | 8808 |

どれも片側 1,000 USD、全体 30,000 USD まで。reyagap と nadogap の対象は、Hyperliquid の標準の perp に名前が対応する銘柄だけです。edgexgap と extendedgap は下の xyz も使います。
**距離は multigap で使っていた幅を引き継いだもので、成績で選んだ値ではありません。**

## multigap からの変更 (2027-01-02)

複数の取引所を 1 つの口座で動かす multigap をやめ、取引所ごとに分けました (オーナーの決定)。Paradex は pdxgap が担当します。

- ヘッジ先は Hyperliquid だけ (前は Binance と、ほかの DEX のうち一番良い所)
- **成行での入口はなくなりました** (前は 2 つの取引所の差が 0.5% 以上なら成行で両側を取っていた)
- 300 秒で必ず閉じる決まりはなくなり、pdxgap と同じく指値で閉じるまで持ちます (24 時間を超えると印 `max_hold`)
- 指値は選んだ 1〜2 銘柄でなく、対応する銘柄の全部に置きます
- VPS の前の記録 (`/var/lib/trade-bot-multigap-paper/`) は消していません。サービスは次の更新で止まります

## 株・商品など (xyz)

edgexgap と extendedgap は、Hyperliquid の中にある別の運営者の市場 (HIP-3) の **xyz** もヘッジ先に使います (設定 `hl_dexes = ["xyz"]`、2027-01-02 オーナーの決定)。
株・商品・指数・為替が対象です。`hl_dexes = []` にすればコインだけに戻ります。

- **手数料は銘柄ごとに違います。** 公式の式 `標準 × 2 (成長モードなら、さらに × 0.1)` から起動時に計算します。ほとんどが片道 0.009%、金と MSTR は 0.09%
- 名前が違うものは対応表 (`XYZ_NAMES`) でつなぎ、値段の比が 10% 以上ずれる組は別物として外します。edgeX の QNT (コイン) と GIGADEV (値段が約 9% 違う) は設定で外しています
- コインと株・商品などの成績は、`report` と Grafana の「種類別」で分けて見られます
- **本番との違い:** xyz の多くの銘柄は、証拠金を銘柄ごとに分けて置く必要があります (paper では再現していません)。運営者は取引を止めて、その時の値段で精算できます
- 株は市場の休みや決算で値段の付き方が変わります。コインと同じ ±1% でよいかは分かっていません

## pdxgap と違うところ

- **板は最良気配だけ**を受けます。指値より前に並んでいる量 (先客) は分からないので「不明」と記録します
- **出口の指値が板を跨ぐときは、跨がない所まで有利な側に寄せて**置きます (`exit_inside = true`)。取引所の値段が Hyperliquid より少し低いまま
  動かないことがあり、基準ちょうどの指値だと断られ続けて閉じられないためです
- 取引所側の資金調達は、60 秒ごとに取る率を時間に比例して積む概算です。止まっていた間の分は入らず、印 `maker_funding_gap` が付きます
- Binance の値段は読みません (比較の記録は pdxgap だけ)

## 動かす

```bash
uv run python -m tbf.dexgap reya check               # 公開 API と WebSocket が読めるか
uv run python -m tbf.dexgap reya run                 # 動かす (Ctrl-C で止める)
uv run python -m tbf.dexgap reya report --hours 24   # 集計
```

`reya` を `nado`・`edgex`・`extended` に替えます。設定は `<取引所>gap.toml`、状態は `data/<取引所>gap/state.json`。

main に入ると、VPS では `deploy/services/` の 4 つのサービスが自動で起動します。状態は `/var/lib/trade-bot-<取引所>gap/`。

```bash
journalctl -u reyagap -f
cd /opt/trade-bot-factory && sudo -u tradebot /opt/trade-bot-venv/bin/python -m tbf.dexgap reya report --state /var/lib/trade-bot-reyagap/state.json
```

Grafana は「価格差 bot (paper)」の bot の切り替えで見ます。

## 収益の試算 (2027-01-02)

**いまの ±1% で利益が出る根拠はまだありません。** edgexgap と extendedgap の、Hyperliquid に対応する全銘柄を足のデータで計算しました。

- 1 分足 3.4 日分で「1 分ごとに置き直し、刺さった分の終値でヘッジする」とすると、1 日あたり edgexgap -217 USD、extendedgap -241 USD (片側 1,000 USD)。
  5 分足 17 日分でも向きは同じです
- 負ける理由: 指値が刺さるのは、たいてい Hyperliquid も動いたときです。入口で 1% 離していても、ヘッジの時点で残る差はほぼ 0 で、出口でも同じ損が出ます
- 本物の bot は 5 秒ごとに置き直し、約 1 秒後にヘッジするので、これより良くなると見ています。どれだけ良いかは足のデータでは分からず、paper の記録で決めます
- XTEN は Hyperliquid の板が薄く、1,000 USD のヘッジに片道約 0.4% かかります。試算でも負けが目立ったので、2 つの bot の設定で外しました
- 資金調達は入れていません。板のコストは今の板を 1 回測った値です

## 気をつけること

- **取引所と Hyperliquid の値段には、ふだんから差があります。** 差が距離に近い銘柄では、値段が走らなくても刺さり、戻らずに持ち続けることがあります。
  距離が ±5% の pdxgap より影響が大きいので、最初に見る数字です (`<bot>_market_gap_bps`)
  2027-01-02 に 1 回だけ測った全銘柄の中央値は Reya -0.12%、Nado 0%、edgeX -0.11%、Extended -0.11% (Extended の XTEN は -0.77%)。
  Nado 以外は、買いから入ると閉じるまで長くかかるおそれがあります
- Hyperliquid の WebSocket は **1 つの IP で 10 接続まで** (公式文書)。価格差 bot は 1 つにつき 1 接続使います。同じサーバーで Hyperliquid を使う bot を増やすときは数えること
- Nado と Extended は、つないだ直後に板が届かない銘柄があります。届くまでの約定は数えません
- Reya の約定 (`ORDER_MATCH`) は、あとで取り消されることがあります。その損は入っていません
- 注文の順番、本物の遅れ、証拠金と清算、各社の値幅制限は再現していません。各社を日本から使ってよいかも確かめていません
