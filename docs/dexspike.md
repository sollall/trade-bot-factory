# OKX DEX の 1 秒の動きを見る (`tbf/dexspike`)

OKX DEX の REST API で 1 秒足を 30 秒ごとにまとめて取り、1 秒で大きく (既定 2%) 動いた瞬間を拾います。**見るだけで、注文はしません。**

最初は WebSocket で受けていましたが、OKX DEX の WebSocket は Market API の有料プラン (月 99 ドルから) が要り、無料のキーでは `60036 WebSocket access requires an active Market API subscription.` で断られるのでやめました。
REST の `GET /api/v6/dex/market/candles?bar=1s` は無料枠 (Basic API で月 10 万回) で使えます。1 回で直近 70 本 (70 秒分) を取るので、30 秒ごとでも 1 秒足は取りこぼしません。30 秒ごとで月 9 万回ほどです。
**`DEXSPIKE_POLL_SEC` を 27 秒より短くすると無料枠を超えます。** 取れないときは間を 10 分まで空けて取り直します (落ちません)。
手元で何も指定しないときに見るのは Ethereum の PAXG (ゴールド) です。サーバーで見るものは下の「VPS で常駐」のとおり、リポジトリに書いてあります。

見えたヒゲを実際に拾いに行くのは okxlimit の `[[books]]` です (`docs/okxlimit.md` の「ヒゲを拾い続ける」)。dexspike は拾う側には使われていません
(指値は置きっぱなしなので、1 秒足が届く速さは拾えるかどうかに関係しません)。

## 手元で

```bash
export OKX_API_KEY=...  OKX_SECRET_KEY=...  OKX_PASSPHRASE=...   # okxlimit と同じキー
uv run python -m tbf.dexspike                          # Ctrl-C まで
uv run python -m tbf.dexspike --threshold 0.5 --hours 24
uv run python -m tbf.dexspike --token 501:So11111111111111111111111111111111111111112 --threshold 1   # Solana の wSOL を 1% で
```

`--token` は `チェーン番号:コントラクト`。Ethereum などは `1:0x...`、Solana は `501:ミントのアドレス`。見られるのは 1 度に 1 つです。

1 秒足は全部 `data/dex_spike/<token>_1s.jsonl` に、拾ったものは `<token>_spikes.jsonl` に残ります。

## VPS で常駐 (Grafana に出す)

`deploy/services/dexspike.service`。main に入れば、ほかの常駐の道具と同じく自動で入って起動します (`docs/vps.md`)。
鍵が無いあいだは「鍵待ち」で待っています。サーバーの上で:

```bash
sudo nano /etc/trade-bot/dexspike.env      # okxlimit.env の OKX_API_KEY / OKX_SECRET_KEY / OKX_PASSPHRASE の 3 行を写す
sudo systemctl restart dexspike
journalctl -u dexspike -f                  # 「取れた」「動いた …」が出る
```

秘密鍵 (`OKXLIMIT_PRIVATE_KEY`) は写しません。見るだけなので要りません。

**見るトークンと拾う大きさ**は `deploy/services/dexspike.service` の `DEXSPIKE_TOKEN` / `DEXSPIKE_THRESHOLD` に書いてあります (いまは Solana の wSOL を 1%)。
ここを変えて main に入れれば、サーバーは自動で切り替わります。サーバーで手を動かす必要はありません。
`/etc/trade-bot/dexspike.env` に同じ名前の行を書くと、そちらが優先されます。**その行が残っていると main を変えても切り替わらない**ので、
自動に任せるなら行頭に `#` を付けておきます。

Grafana のダッシュボード「trade-bot-factory 検証」の「dexspike」の欄に出ます。

- **値段と指値**: 終値の線に、直近 1 分の 1 秒足の高値・安値の帯と、okxlimit の指値 (赤い点線) を重ねます
  灰色の点線は、終値から上下に「拾う大きさ」(既定 2%) だけ離れた値段です。1 秒でここを超えると拾う目安です
  (実際の判定は 1 秒前の終値から測るので、ぴったりではありません)。売りの指値は okxlimit に無いので、赤い線は買いだけです
- **1 秒の間の動き**: 直近 1 分の中で、1 秒の間に上・下に動いた最大。点線が拾う大きさ
- **拾った瞬間**: 時刻・動き・値段の一覧

Prometheus は 1 分に 1 回しか数字を集めないので、1 秒足そのものは線になりません。
1 秒のヒゲは「直近 1 分の最大」と「拾った瞬間の一覧」で見えるようにしています。
常駐では 1 秒足を全部は書きません (1 日 8MB ほどになるので)。拾ったものは `/var/lib/trade-bot-dexspike/` に残ります。

## まだ確かめていないこと

- Solana のトークン (wSOL など) で 1 秒足が返ってくるか。アドレスの形は通るようにしたが、本物のキーでは未確認

- 本物のキーで REST の 1 秒足 (`bar=1s`) が返ってくるか。公式文書 (https://web3.okx.com/onchainos/dev-docs/market/market-candlesticks) には 1s が載っている
- 返ってくる足の並び順 (文書に書いていない)。取ったあとで古い順に並べ直しているので、どちらでも動く
- 取引の少ない PAXG で、取引の無い秒に足が来るかどうか。来なければ「最後の 1 秒足からの経過」が伸びる
- 無料枠を使い切ったときの返り方 (402 らしいが未確認)。取れないときは間を空けて取り直すだけなので、落ちはしない
- 1 秒足の値段は USD 建て、okxlimit の指値は USDC 建てなので、重ねた線は少しずれることがある
