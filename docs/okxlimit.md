# OKX DEX で指値を出す (`tbf/okxlimit`)

OKX DEX の「Intent 注文」を使って、指値で売買します。bot (`bots/`) とは別の、手元や VPS で動かす道具です。

## 仕組み

OKX の公開 API には、置きっぱなしにできる指値がありません (古い `limit-order` の API は 404 を返します)。
代わりに Intent 注文を使います。「最低これだけ受け取る」と署名した注文で、ソルバーが約定させます。**ガス代は要りません。**
ただし 1 回の注文は最長 300 秒で切れます。そこで、こう動かします。

```
 poll_interval_sec 秒ごとに見積もりを取る
   署名する最低受取量 < 指値  -> 待つ
   署名する最低受取量 >= 指値 -> 中身を確かめて署名し、注文を出す
        約定               -> 終わり (二度と出さない)
        期限切れ・約定せず -> 見張りに戻る
        残高か承認が足りない・取り消し -> 止まる (直したら reset)
```

- 指値の判定は、見積もりの値ではなく **署名する最低受取量** でします。なので指値より悪い値では約定しません
- 置きっぱなしではないので、**動かしている間しか効きません**。一瞬のヒゲは拾えません (見に行く間隔より短い動きは見えない)
- 使えるチェーンは Ethereum (1)・BNB チェーン (56)・Arbitrum (42161)・Base (8453)・X Layer (196)

## 準備

1. OKX の開発者ポータルで API キーを作る (API Key・Secret Key・Passphrase)
2. `okxlimit.toml` に自分のウォレットのアドレスと指値を書く
3. 環境変数を入れる。**鍵はファイル・ログ・コミットに書かない**

```bash
export OKX_API_KEY=...  OKX_SECRET_KEY=...  OKX_PASSPHRASE=...
export OKXLIMIT_PRIVATE_KEY=0x...        # 本当に注文するとき (--send) と cancel のときだけ
uv sync --group okxlimit                 # 署名に使う eth-account を入れる (--send のときだけ要る)
```

専用のウォレットを作り、指値に使う額だけ入れておくのを勧めます。

## 使い方

```bash
uv run python -m tbf.okxlimit check       # 設定と API キーの確認。いまの見積もりと指値を並べて出す
uv run python -m tbf.okxlimit approve     # 売るトークンの承認 (approve) に要る tx の中身を出す
uv run python -m tbf.okxlimit run         # ドライラン。指値に届いても注文しない
uv run --group okxlimit python -m tbf.okxlimit run --send     # 届いたら本当に注文する
uv run python -m tbf.okxlimit status      # 指値ごとの状態と、出した注文の状態
uv run --group okxlimit python -m tbf.okxlimit cancel --order buy-paxg
uv run python -m tbf.okxlimit reset --order buy-paxg          # 約定済み・停止中の指値をもう一度使う
```

- 承認 (approve) の tx はこの道具では送りません。`approve` が出した中身を自分のウォレットから送ります。
  承認先は OKX の API が返したアドレスです。送る前に [公式の一覧](https://web3.okx.com/onchainos/dev-docs/trade/dex-smart-contract) と照らしてください
- 状態は `data/okxlimit_state.json` に残ります。再起動しても、約定した指値をもう一度出すことはありません

## 署名する前に確かめていること

署名する中身は OKX が作って返します。そのまま信じず、次が頼んだ通りかを確かめ、1 つでも違えば署名しません。

- 持ち主と受取先が自分のウォレット
- 売る・買うトークンと、売る量
- 最低受取量が指値以上
- 期限が今から 300 秒 + 余裕の内
- チェーン。`settlement_contract` を書いていれば署名の検証先も
- 手数料の行 (`commissionInfos`) が付いていない (`allow_commission = true` で許す)
- honeypot と判定されていない

注文を投げた直後に通信が切れると、出たかどうかが分かりません。そのときは、その署名が切れる時刻まで次を出しません (二重に買わないため)。

## まだ確かめていないこと

- **本物の API キーでは一度も動かしていません。** 確かめたのは、仕様書の通りに組んだこと、各 API の入口が生きていること (キー無しで「キーが無い」と返る)、偽の API でのテストです
- `commissionInfos` がふだん付くのかどうか。付くなら既定では署名を断るので、`check` と `run` (ドライラン) のログで分かります
- Intent 注文で使う承認先が、`approve-transaction` の返すアドレスで正しいか (仕様書はそう読めますが、少額で確かめてください)
- お試しの API キーは 1 秒に 1 回まで・60 日で切れます

最初は `run` (ドライラン) でログを眺め、次に少額で `--send` を試すのが安全です。
