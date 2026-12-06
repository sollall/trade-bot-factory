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

## 置きっぱなしにする (`resting = true`)

上の動かし方だと、見に行く間隔 (10 秒) より短い動きは拾えません。指値に `resting = true` を書くと、見積もりが届くのを待たずに、
**最低受取量を指値に書き換えた注文を先に出しておきます**。注文が生きている間 (`expiration_sec`、最長 300 秒) に値段が届けば、
ソルバーが約定させられます。切れたらすぐ出し直します。

- 書き換えるのは最低受取量だけで、必ず指値ちょうどにします。署名の前の確認も同じなので、**指値より悪くは約定しません**
- 見積もりがすでに指値に届いているときは、今まで通り OKX の見積もりのまま出します
- **OKX がこの注文を受け付けるかは、本物では確かめていません。** 見積もりと違う受取量は断られるかもしれません。
  断られたら 300 秒はふつうの見張りに戻り、ログに「置きっぱなしの注文を断られた」と出ます。毎回これが出るなら、この機能は使えません
- 受け付けられても、**ソルバーが一瞬の動きで本当に約定させるか**は別の話です。少額で動かして、Grafana の履歴で確かめてください
- 急に大きく下げたとき、相場が指値よりずっと良くても、指値ちょうどで約定することがありえます (良くなった分が自分に返るかは未確認)
- 出し直しが続くので、「出した注文の履歴」は期限切れの行で埋まります (`expiration_sec = 300` にすると半分近くに減ります)
- 売るトークンと承認は、注文が出ている間ずっと要ります。足りないと指値は停止します

## 準備

1. OKX の開発者ポータルで API キーを作る (API Key・Secret Key・Passphrase)
2. `okxlimit.toml` に自分のウォレットのアドレスと指値を書く
3. 環境変数を入れる。**鍵はファイル・ログ・コミットに書かない**

```bash
export OKX_API_KEY=...  OKX_SECRET_KEY=...  OKX_PASSPHRASE=...
export OKXLIMIT_PRIVATE_KEY=0x...        # 本当に注文するとき (--send) と cancel のときだけ
uv sync                                  # 署名に使う eth-account も入る
```

専用のウォレットを作り、指値に使う額だけ入れておくのを勧めます。

ウォレットのアドレスは `okxlimit.toml` の `wallet` の代わりに、環境変数 `OKXLIMIT_WALLET` に書けます (あればこちらが優先。
`wallet` の行は消してかまいません)。手元で `.env` にまとめるなら `uv run --env-file .env python -m tbf.okxlimit ...` で読ませます
(`.env` は `.gitignore` に入っています)。サーバーでは下の `/etc/trade-bot/okxlimit.env` に書きます。

## 使い方

```bash
uv run python -m tbf.okxlimit check       # 設定と API キーの確認。いまの見積もりと指値を並べて出す
uv run python -m tbf.okxlimit approve     # 売るトークンの承認 (approve) に要る tx の中身を出す
uv run python -m tbf.okxlimit run         # ドライラン。指値に届いても注文しない
uv run python -m tbf.okxlimit run --send     # 届いたら本当に注文する
uv run python -m tbf.okxlimit status      # 指値ごとの状態と、出した注文の状態
uv run python -m tbf.okxlimit cancel --order buy-paxg
uv run python -m tbf.okxlimit reset --order buy-paxg          # 約定済み・停止中の指値をもう一度使う
```

- 承認 (approve) の tx はこの道具では送りません。`approve` が出した中身を自分のウォレットから送ります。
  承認先は OKX の API が返したアドレスです。送る前に [公式の一覧](https://web3.okx.com/onchainos/dev-docs/trade/dex-smart-contract) と照らしてください
- 状態は `data/okxlimit_state.json` に残ります。再起動しても、約定した指値をもう一度出すことはありません

## VPS で動かしっぱなしにする

bot と同じサーバー (`docs/vps.md`) で、常に見張らせます。**サーバーでの設置作業はありません。main に入っていれば、
サーバーの更新 (自動更新なら main へのマージ) のたびに勝手に入って起動し、Grafana にも出ます**
(`deploy/services/okxlimit.service`。仕組みは `docs/vps.md` の「常駐の道具」)。指値を変えるのも `okxlimit.toml` を変える PR をマージするだけです。

サーバーでやるのは鍵を書くことだけです。鍵のファイルのひな形は更新のときに置かれます (root だけ読める。リポジトリには入れない):

```bash
sudo nano /etc/trade-bot/okxlimit.env      # 行頭の # を外して値を書く
sudo systemctl restart okxlimit
```

```
OKX_API_KEY=...
OKX_SECRET_KEY=...
OKX_PASSPHRASE=...
OKXLIMIT_WALLET=0x...            # 自分のウォレットのアドレス (okxlimit.toml の wallet より優先)
# OKXLIMIT_PRIVATE_KEY=0x...     # 本当に注文するときだけ
# OKXLIMIT_SEND=1                # これがあるときだけ本当に注文する。無ければドライラン (ログを出すだけ)
```

- **鍵を書くまでは「鍵待ち」で動いています** (見積もりも注文もしない)。落ちているのではなく待っているだけで、
  Grafana の okxlimit の欄に「鍵待ち」と出ます。ログにも足りない鍵の名前が出ます
- 動いているか: `systemctl status okxlimit` / ログ: `journalctl -u okxlimit -f`
- **本当に注文するかは、サーバーの上でだけ決めます** (`OKXLIMIT_SEND=1`)。PR のマージでは切り替わりません。
  変えたら `sudo systemctl restart okxlimit`
- 状態は `/var/lib/trade-bot-okxlimit/state.json`。`status` / `reset` / `cancel` をサーバーで使うときは、同じ鍵と状態を渡し、
  サービスと同じ `tradebot` で動かします (root で動かすと状態のファイルが root のものになり、サービスが書けなくなる)。最後の `status` を差し替えて使う:
  ```bash
  sudo bash -c 'set -a; . /etc/trade-bot/okxlimit.env; set +a; cd /opt/trade-bot-factory; export OKXLIMIT_STATE_PATH=/var/lib/trade-bot-okxlimit/state.json; exec sudo -E -u tradebot /opt/trade-bot-venv/bin/python -m tbf.okxlimit status'
  ```
- 全部の指値が終わっても (約定・停止)、サービスは止まらずに最後の状態を出し続けます。もう一度見張らせるには `reset` してから `sudo systemctl restart okxlimit`
- このサーバーでは動かさないとき: `sudo SERVICES_OFF="okxlimit" bash /opt/trade-bot-factory/deploy/setup-bot-server.sh`
  (サーバーが覚えます。戻すときは `SERVICES_OFF=""`)。どのサーバーでもやめるなら、main から `deploy/services/okxlimit.service` を消します
- okxlimit の起動に失敗しても、bot の更新は戻しません (更新のログに警告が出るだけ)

### Grafana で見る

サービスは `127.0.0.1:8789/metrics` に数字を出し、bot と同じ Grafana (`docs/vps.md` の「Grafana で見る」) の
ダッシュボードの下の方「okxlimit」に出ます: 動いているか・鍵があるか・本番かドライランか、指値ごとの状態、指値までの距離 (%)、
最低受取量と指値の推移、エラーの数、最後に見積もりが取れてからの時間、**指値の値段と今の値段**、**出した注文の履歴**。**Grafana 側の作業もありません**
(見張り先はサーバーの更新のたびに作り直され、アラートの変更も Prometheus に読み直させます)。

- アラート (`deploy/monitoring/prometheus/alerts.yml`): 止まった (`ServiceDown`)・鍵待ち (`OkxlimitNotConfigured`)・
  見積もりが 5 分取れない・エラーが続く・指値が停止した・約定した
- 「指値の値段 と 今の値段」: 指値・注文が出る値段 (署名する最低受取量を値段に直したもの)・見積もり。買い (`max_price`) は
  「注文が出る値段」が指値まで下がると、売り (`min_price`) は指値まで上がると注文が出ます。`okxlimit.toml` の指値を変えると、指値の線も動きます
- 「出した注文の履歴」: 注文 1 件ごとに、出した時刻・指値の値段・出したときの値段・結果 (結果待ち / 約定 / 期限切れ / 約定せず / 無効 /
  取り消し / 出たか不明)。指値ごとに新しい方から 50 件で、状態のファイルに残るので再起動や `reset` でも消えません。
  OKX に断られた注文 (出ていない) は載せません。この機能が入る前に出した注文は載りません
- ドライランでも、指値に届いた瞬間を「ドライラン (本番なら出していた)」として同じ表に 1 行残します (回は `d1`, `d2`, …)。
  届いている間は 1 行だけで、いったん離れてまた届くと次の行が増えます。署名前の確認で断るもの (手数料の行など) は載せません。
  結果 (約定したか) は分かりません。本物の注文とは別に 50 件まで残し、本物の回数 (`okxlimit_order_submissions_total`) には数えません。
  置きっぱなし (`resting`) の「指値で出しておく」分は、届いていないので載りません
- 手元で動かすときも `--metrics-port 8789` (か `OKXLIMIT_METRICS_PORT`) を付ければ同じ数字が出ます
  (付けると、鍵が無くても・全部終わっても止まらずに待ちます。止めるのは Ctrl+C)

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
