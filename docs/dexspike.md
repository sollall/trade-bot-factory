# OKX DEX の 1 秒の動きを見る (`tbf/dexspike`)

OKX DEX の WebSocket で 1 秒足を受け、1 秒で大きく (既定 2%) 動いた瞬間を拾います。**見るだけで、注文はしません。**
既定で見るのは Ethereum の PAXG (ゴールド) です。

## 手元で

```bash
export OKX_API_KEY=...  OKX_SECRET_KEY=...  OKX_PASSPHRASE=...   # okxlimit と同じキー
uv run python -m tbf.dexspike                          # Ctrl-C まで
uv run python -m tbf.dexspike --threshold 0.5 --hours 24
```

1 秒足は全部 `data/dex_spike/<token>_1s.jsonl` に、拾ったものは `<token>_spikes.jsonl` に残ります。

## VPS で常駐 (Grafana に出す)

`deploy/services/dexspike.service`。main に入れば、ほかの常駐の道具と同じく自動で入って起動します (`docs/vps.md`)。
鍵が無いあいだは「鍵待ち」で待っています。サーバーの上で:

```bash
sudo nano /etc/trade-bot/dexspike.env      # okxlimit.env の OKX_API_KEY / OKX_SECRET_KEY / OKX_PASSPHRASE の 3 行を写す
sudo systemctl restart dexspike
journalctl -u dexspike -f                  # 「つないだ」「動いた …」が出る
```

秘密鍵 (`OKXLIMIT_PRIVATE_KEY`) は写しません。見るだけなので要りません。

Grafana のダッシュボード「trade-bot-factory」の「dexspike」の欄に出ます。

- **値段と指値**: 終値の線に、直近 1 分の 1 秒足の高値・安値の帯と、okxlimit の指値 (赤い点線) を重ねます
- **1 秒の間の動き**: 直近 1 分の中で、1 秒の間に上・下に動いた最大。点線が拾う大きさ
- **拾った瞬間**: 時刻・動き・値段の一覧

Prometheus は 1 分に 1 回しか数字を集めないので、1 秒足そのものは線になりません。
1 秒のヒゲは「直近 1 分の最大」と「拾った瞬間の一覧」で見えるようにしています。
常駐では 1 秒足を全部は書きません (1 日 8MB ほどになるので)。拾ったものは `/var/lib/trade-bot-dexspike/` に残ります。

## まだ確かめていないこと

- 本物のキーで 1 秒足が流れてくるか (お試しキーで WebSocket が使えるかも含む)。偽のキーでは `Invalid apiKey` が返り、接続先とログインの形は合っています
- やり方は OKX 公式文書ではなく、第三者のまとめ (github.com/Sarnav07/Nexus.AI の `okx-dex-market/references/ws-protocol.md`) に合わせています
- 取引の少ない PAXG で、取引の無い秒に足が来るかどうか。来なければ「最後の 1 秒足からの経過」が伸びます
- WebSocket の値段は USD 建て、okxlimit の指値は USDC 建てなので、重ねた線は少しずれることがあります
