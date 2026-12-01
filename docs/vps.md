# VPS (AWS など) で bot を動かす

常時起動のサーバー 1 台で bot を動かします。入口は `python -m tbf.server`、中身は `tbf/worker/` です。

| | |
|---|---|
| DB | sqlite ファイル (`/var/lib/trade-bot-<mode>/bot.sqlite`) |
| 毎分の実行 | サーバー内のループ (毎分 0 秒) |
| 高頻度 bot (N 秒ごと) | サーバー内のループ (下の「高頻度 bot」) |
| 設定・鍵 | `/etc/trade-bot/<mode>.env` (root だけ読める) |
| 更新 | サーバーでスクリプトを実行。自動更新を有効にすれば、サーバーが main を見に行って更新 |
| 外に出る IP | 固定にできる (取引所の鍵を IP で制限できる) |

**先に知っておくこと**

- paper と live は別のサービス・別の DB です。bot の口座は `capital` から始まります。
- **同じ bot を 2 台のサーバーで live にしない。** 同じ取引所口座に二重に発注します。
- 既定では、main にマージしても VPS は更新されません。自動更新を有効にすると、**main へのマージが VPS の更新になります** (下の「自動更新」)。
- サーバーは 1 台です。落ちたら全部止まるので、`HEARTBEAT_URL` で外から見張ってください (`docs/ops.md`)。

## AWS で用意するもの

- **サーバー**: Lightsail か EC2 の一番小さいもので足ります (1 vCPU / 1GB)。OS は **Ubuntu 24.04** (Python 3.12 が要る)。
  ARM (t4g) でも動きます (依存を足すときは、ARM 用の配布があるものを選ぶ)。**作成時に SSH 公開鍵を登録**する。
- **固定 IP**: live で使うなら付ける (EC2 は Elastic IP、Lightsail は静的 IP)。Binance の API キーをこの IP に制限するため。
- **ファイアウォール** (セキュリティグループ): 入ってくる通信は **SSH (22) を自分の IP からだけ**。
  ダッシュボードのポートは開けません (SSH トンネルで見る)。
- **リージョン**: **US は避ける。** Binance は US の IP に 451 を返します (`docs/market-data.md`)。
  それ以外のリージョンから届くかは、設置後に `check --net` で確かめます (下)。

## 設置 (paper)

サーバーに SSH で入って:

```bash
git clone https://github.com/sollall/trade-bot-factory.git /tmp/tbf
sudo bash /tmp/tbf/deploy/setup-bot-server.sh
```

スクリプトがやること: 自動セキュリティ更新、SSH の鍵認証のみ化、ファイアウォール (外からは SSH のみ)、fail2ban、
ログイン不可の専用ユーザー `tradebot`、コードは root 所有 (`/opt/trade-bot-factory`)、
systemd のサンドボックス (`deploy/trade-bot@.service`)、起動、新しい版の tick 完了の確認。

そのあと設定を書いて再起動:

```bash
sudo nano /etc/trade-bot/paper.env        # ADMIN_TOKEN, WEBHOOK_URL など
sudo systemctl restart trade-bot@paper
cd /opt/trade-bot-factory && sudo -u tradebot /opt/trade-bot-venv/bin/python -m tbf.server check --mode paper --net   # 価格の取得元に届くか
```

## 見る

```bash
systemctl status 'trade-bot@*'
journalctl -u trade-bot@paper -f
curl -s http://127.0.0.1:8787/healthz                 # サーバーの中から (paper は 8787、live は 8788)
ssh -L 8787:127.0.0.1:8787 ubuntu@<サーバー>          # 手元から。http://localhost:8787/ でダッシュボード
```

エンドポイントは README の「監視」にあります。`HEARTBEAT_URL` を設定すると、サーバーごと落ちたことも外から分かります。

## Grafana で見る

資産・リターン・ドローダウン・持ち高などの推移をグラフで見るなら、同じサーバーに Grafana を置きます
(`deploy/monitoring/docker-compose.vps.yml`)。bot の数字を 1 分ごとに集めて 90 日ぶん保存します。
メモリは 2GB あると安心です (1GB だと bot と合わせてぎりぎり)。

先に `/etc/trade-bot/<mode>.env` に `ADMIN_TOKEN` を設定して、bot を再起動しておきます。サーバーで:

```bash
sudo apt-get install -y docker.io docker-compose-v2
cd /opt/trade-bot-factory/deploy/monitoring
sudo mkdir -p secrets prometheus/secrets
openssl rand -base64 24 | sudo tee secrets/grafana_admin_password      # Grafana の admin のパスワード (控えておく)
echo -n '<paper の ADMIN_TOKEN>' | sudo tee prometheus/secrets/paper_token > /dev/null
echo -n '<live の ADMIN_TOKEN>'  | sudo tee prometheus/secrets/live_token  > /dev/null   # live を動かしていれば
sudo chmod 600 secrets/* prometheus/secrets/*
sudo chown 472 secrets/grafana_admin_password      # コンテナの中の Grafana のユーザー
sudo chown 65534 prometheus/secrets/*              # コンテナの中の Prometheus のユーザー
sudo docker compose -f docker-compose.vps.yml up -d
```

live を動かしていなければ、`prometheus/prometheus.vps.yml` の `trade-bot-live` の job を消してください
(このファイルを書き換えると、次の更新で元に戻ります。消したままにしたいなら、その変更を main に入れてください)。

手元から:

```bash
ssh -L 3000:127.0.0.1:3000 ubuntu@<サーバー>      # http://localhost:3000  (admin / 上のパスワード)
```

ダッシュボード「trade-bot-factory」が最初から入っています。数字が出るまで 1〜2 分かかります。
Grafana も `127.0.0.1` でしか待ち受けないので、ファイアウォールは SSH のみのままです。出先から見たいときは次の節。
アラートの一覧は `-L 9090:127.0.0.1:9090` も付けて http://localhost:9090/alerts (中身は `docs/ops.md`)。

## 出先から見る (Tailscale)

SSH トンネルなしで、出先のスマホや PC から Grafana を開けるようにします。Tailscale は自分の端末同士だけがつながる
専用の網を作るもので、サーバーから外へつなぎに行くので **AWS のファイアウォールは SSH のみのまま**で済みます。
ドメインは要りません。

1. [Tailscale](https://tailscale.com/) のアカウントを作り、見るのに使うスマホ・PC にアプリを入れてログインする
2. サーバーに入れて、同じアカウントでログインする:
   ```bash
   curl -fsSL https://tailscale.com/install.sh | sh
   sudo tailscale up              # 表示された URL をブラウザで開いてログイン
   ```
3. Grafana を網の中に出す:
   ```bash
   sudo tailscale serve --bg 3000         # https://<サーバーの名前>.<網の名前>.ts.net → サーバー内の Grafana
   sudo tailscale serve status            # 出している URL を確認
   ```
   初回は「HTTPS を有効にしてください」と URL が出ることがあります。開いて有効にしてから、もう一度実行します。
4. Tailscale をつないだ端末のブラウザで、`serve status` に出た URL を開く (admin / Grafana のパスワード)

- **`tailscale funnel` は使わない。** 名前は似ていますが、こちらはインターネット全体に公開します。使うのは `serve` だけです。
- **Grafana のパスワードは残す。** 端末を失くしたときの二重の鍵です。失くした端末は Tailscale の管理画面から外します。
- **サーバーの鍵の期限を切らさない。** Tailscale の端末は既定で数か月ごとに再ログインが要ります。
  サーバーは管理画面で「Disable key expiry」にしておくと、ある日つながらなくなるのを防げます。
- 止めるとき: `sudo tailscale serve reset`
- bot のダッシュボードも同じやり方で出せます (`sudo tailscale serve --bg --https=8443 8787` → `https://<同じ名前>:8443/`)。
  こちらは bot の停止・再開ができるので、**`ADMIN_TOKEN` を必ず設定**しておきます。
- SSH も網の中の名前で入れます (`ssh ubuntu@<サーバーの名前>`)。これに慣れたら、AWS 側の SSH (22) を閉じることもできます。
  ただし Tailscale が止まると入れなくなるので、AWS のコンソールから入る手段 (EC2 Instance Connect など) を確かめてからにしてください。

> この節のコマンドは実機で確かめていません。Tailscale のバージョンで `serve` の書き方が変わることがあるので、
> 通らなければ `tailscale serve --help` を見てください。

## 更新する・戻す

```bash
sudo bash /opt/trade-bot-factory/deploy/setup-bot-server.sh                  # main の最新に更新
sudo REF=<commit> bash /opt/trade-bot-factory/deploy/setup-bot-server.sh     # 版を指定 (手動で戻すとき)
```

流れ: 新しい版を取り込む → チェック (bot の読み込み、持ち高の取り残し) → 再起動 (未適用の migration を当てて起動) →
`/healthz` で新しい版の tick 完了を確認。確認できなければ直前の版に戻して再起動し、失敗で終わります。

- 再起動は tick の合間に行われます (発注の途中では止めません)。止まるのは数秒で、次の分の tick には間に合います。
- **`bots/` だけの変更は、止めずに読み直します** (再起動の代わりに `systemctl reload`。tick の合間に bot の定義だけ差し替わる)。
  それ以外 (`tbf/`・`migrations/`・`deploy/` など) が 1 つでも変わっていれば、今まで通り再起動です。
  どちらにしたかはスクリプトの出力に出ます。確認と、だめなときに直前の版へ戻して再起動する流れは同じです。
  - 読み直しで引き継ぐもの: 口座・持ち高・`ctx.state` (DB にある)。変わるもの: bot の一覧と定義、`/healthz` の `build`。
  - 読み直しに失敗したら (bot が読めない等)、古い bot のまま動き続け、エラーをイベントと `WEBHOOK_URL` に出します。
  - 再起動になる場合: 止まっている・前回の更新が途中で終わって動いている版が直前の版と違う・
    この仕組みが入る前の版から更新する最初の 1 回・同じ版でスクリプトを実行し直したとき。
  - 必ず再起動したいとき: `sudo RESTART=1 bash /opt/trade-bot-factory/deploy/setup-bot-server.sh`
  - 手で読み直す: `sudo systemctl reload trade-bot@paper`。コードを自分で置き換えたとき用で、チェック
    (持ち高の取り残し) は通りません。普段は上のスクリプトを使ってください。
    `/etc/trade-bot/<mode>.env` の変更は読み直しでは反映されません (`restart` が要る)。
- bot を消す・`deploy` から外す・別名を変えるときのルールは `docs/ops.md`。持ち高が残っていると
  live はチェックで止まります (paper は警告)。**更新の前に**、今動いている版で手仕舞ってください:
  ```bash
  curl -X POST -H "Authorization: Bearer $ADMIN_TOKEN" "http://127.0.0.1:8788/api/bots/<id>/halt?flatten=true"
  ```
  取引所側で処理済みなら `ALLOW_UNMANAGED=<bot id>` を付けてスクリプトを実行すると通せます。

## 自動更新 (サーバーが main を見に行く)

```bash
sudo AUTO_UPDATE=on bash /opt/trade-bot-factory/deploy/setup-bot-server.sh     # 有効にする
sudo AUTO_UPDATE=off bash /opt/trade-bot-factory/deploy/setup-bot-server.sh    # 止める
systemctl list-timers trade-bot-update.timer      # 次にいつ見に行くか
journalctl -u trade-bot-update -n 100             # 何をしたか
```

5 分おきにサーバーが GitHub の main を見て、進んでいたら上の「更新する」と同じ手順で更新します (`deploy/auto-update.sh`)。
サーバーから取りに行くだけなので、外から入る口を開ける必要も、GitHub に鍵を置く必要もありません。

- **失敗したら直前の版に戻り、その版は二度試しません。** main が次に進んだら、また試します。結果は `WEBHOOK_URL` に通知します。
- **文書だけの変更では何もしません** (`*.md`・`docs/`・`.claude/`・`.github/`)。`deploy/` の変更は反映します。
- **`bots/` だけの変更は止めずに読み直し、それ以外は再起動**します (上の「更新する・戻す」と同じ判断)。
- **手動で版を指定して戻したとき** (`REF=<commit>`) は、main が次に進むまで自動更新は保留になります。
  直したコミットを main に入れれば、また自動で進みます。
- **GitHub Actions のテストは待ちません。** main に入った時点で更新します。テストは PR の CI で通してからマージしてください。
- **live に承認を挟む仕組みはありません。** live を対象にしていれば、main へのマージがそのまま live の更新です
  (順番は paper → live で、paper で新しい版の動作を確認できなければ live には進みません)。
  承認を挟みたい場合は、自動更新を使わず手動で更新してください。

## 依存を足す

サーバーは、リポジトリの `requirements.txt` (版とハッシュを固定した一覧) を venv (`/opt/trade-bot-venv`) に入れて、その Python で動きます。
今は依存なし (ファイルは空) です。足すとき:

```bash
# pyproject.toml の dependencies に足してから
uv lock
uv export --frozen --no-dev --no-header --format requirements-txt -o requirements.txt
```

- `requirements.txt` が `uv.lock` と合っているかはテスト (`tests/test_requirements.py`) が見ます。
- 更新のとき (手動・自動) に、スクリプトが一覧の変化を見て入れ直します。入れられなければ更新を中止し、動いているものはそのままです。
  戻すときは、直前の版の一覧で入れ直します。依存の変更は必ず再起動になります (読み直しでは拾いません)。
- **venv を作るのは、この仕組みが入ったあとのスクリプトです。** それより前に設置したサーバーは、この仕組みを含む版への更新を
  **2 回**通してから (1 回目は古いスクリプトが動くので venv が無く、OS の Python で動き続ける)、依存を使うコードを入れてください。
  確かめ方: `ls /opt/trade-bot-venv/bin/python`。
- サービスは書き込み + 実行できるメモリを禁じています (`MemoryDenyWriteExecute`)。JIT を使うライブラリ (numba など) は動きません。
- アビトラのシャドーモード (`deploy/arb-shadow.service`) は OS の Python のままです。

> この節の仕組み (`setup-bot-server.sh` の venv 作成、`deploy/run-bot.sh` からの起動) は、venv を作って入れる部分だけ手元で確かめました。
> サーバーの上 (systemd からの起動、更新と巻き戻し) は実機で確かめていません。

## 高頻度 bot (N 秒ごとに動く bot)

確定足ごとではなく、数秒おきに戦略を呼びたい bot は `interval` (秒) を付けます。

```bash
python scripts/new_bot.py my_fast_bot --fast     # bots/_template_fast からコピー (interval=5, 1 分足, paper)
```

```python
def strategy(ctx):
    px = ctx.price                 # 主銘柄のいまの値段 (複数銘柄は ctx.prices["別名"])
    last = ctx.closes[-1]          # 確定足。足が変わるまで同じ中身
    ...
    return None                    # 戻り値は普通の bot と同じ (目標の持ち高比率 / 気配 / None)

bot = Bot(id="my_fast_bot", instruments={"main": perp("BTC")}, interval=5, timeframe="1m", lookback=50, ...)
```

動き方:

- `interval` 秒ごと (時刻を `interval` の倍数に揃える) に、いまの値段を取り、監視 (DD・日次損失・連敗 → 停止) をして、戦略を呼びます。
- 足とファンディングは、`timeframe` の**確定足が変わったときだけ**取り直します。資産推移 (equity) の点も足 1 本に 1 点です。
  取れた足に直近の確定足がまだ入っていなければ、5 秒おきに足だけ取り直します (足の確定から 30 秒まで)。
- 口座を DB に書くのは、約定したときと `ctx.state` が変わったときだけです。`ctx.state` を毎回書き換える戦略は毎回書くことになります。
- 同じエラーの記録と通知は 60 秒に 1 回までです。
- ダッシュボード・API・停止と再開・日次レポートは普通の bot と同じです。毎分 tick はこの bot を動かしません。

制限と注意:

- **`interval` は 1 秒以上。** 発注 ID が秒単位のためです。
- **気配 (`Decision.quotes`) は paper だけ**です (下の「高頻度 bot の気配」)。live で返すとエラーになります。
- **バックテストは足ごとの近似**です。`timeframe` の足 1 本に 1 回だけ戦略が呼ばれ、足の中の動きは見ません
  (`ctx.price` にはその足の終値が入ります)。バックテストの成績は、秒単位の動きに頼る戦略ほど当てになりません。
- **毎分 tick と同時には走りません。** 毎分 tick・高頻度の 1 回・読み直しは順番に動くので、毎分 tick が動いている間
  (bot の数によっては数秒〜) 高頻度の回は待ち、過ぎた回は飛びます (重ねて取り戻しはしない)。戦略は軽く書き、通信しないでください。
- **取得元の流量制限に注意。** `interval` ごとに価格を取りに行きます (Coinbase は銘柄ごとに 1 リクエスト)。
  短い `interval` × 多い銘柄は 429 を踏みます。足の取り直しに失敗したときは古い足のまま続け、10 秒あけて取り直します。
- **live で発注が失敗したら、その bot は停止します** (手仕舞いはしません)。発注が通ったか分からないまま数秒後に出し直すと
  二重発注になるためです。取引所の持ち高と記録を確かめてから再開してください。
- **`/healthz` は高頻度のループを見ていません** (見ているのは毎分 tick)。高頻度 bot が動いているかは、
  ダッシュボードの最終更新時刻 (`/metrics` の `tbf_bot_updated_timestamp_seconds`) とエラーのイベントで確かめます。

> 高頻度のループと読み直しは、テストと手元での起動 (paper、SIGHUP を送る) で確かめました。

### 高頻度 bot の気配 (指値を置くマーケットメイク。paper だけ)

`Decision(quotes={"別名": Quote(bid, ask, notional, through_bps)})` を返すと、**次に戦略が呼ばれるまで**板に置いておきたい
指値の全体、という意味になります (足ごとの bot の「次の足 1 本」が「次の回まで」になるだけ)。

- 買いと売りは別々の注文として持ちます。書かなかった銘柄・`None` の側は取り消し、空の dict は全部取り消しです。
- **同じ気配は置いたまま。** 前の回と同じ (値段, notional, through_bps) を返した側は置き直しません。どれかが変わった側は「取り消して置き直し」です。
- **置くとき (新規・置き直し) の post-only**: いまの値段がすでに指値を越えていたら置けません (買いは 値段 <= bid、売りは 値段 >= ask)。
  置けなかった側は無い扱いで、同じ気配を返し続ければ毎回置き直しを試みます。
- **約定の判定は毎回、戦略を呼ぶ前**: いまの値段が指値を `through_bps` だけ突き抜けていたら、**指値の値段・メイカー料率**で約定
  (数量 = notional / 指値)。約定した注文は消え、その回の `ctx.fills` に入ります。戦略はその回のうちに在庫を数え直して気配を出し直せます。
- 気配を出す戦略の持ち高は戦略が管理します (目標比率への配分し直しはしません)。約定は `fills` に理由 `quote` で残ります。
- 約定が無く `ctx.state` も変わらない回は DB に書きません。

近似と制限 (成績を読むときに効きます):

- **見ているのは `interval` ごとの値段 1 点です** (取得元の現在値。Hyperliquid は中値)。回と回の間に指値を突き抜けて戻った動き (ひげ) は
  見えないので、**約定は足ごとの版・バックテスト (足の高値・安値で判定) より少なく出ます**。板の最良気配・順番待ちも見ていません (`through_bps` が代わり)。
- **置いてある指値はプロセスの中だけ**にあります (DB には書きません)。次の場面では取り消された扱いになり、約定しません:
  再起動・読み直し (SIGHUP、自動更新)、停止中 (手動・リスク停止)、清算、値段が取れなかった回、足がまだ無くて戦略を呼べなかった回、
  戦略や保存がエラーになった回、戦略が気配を返さなかった回。エラーになった回は、その回に約定していた分も無かったことにします。
- 足の取り直しに失敗して古い足のまま戦略を呼んだ回は、気配を返していれば置いたままです (足が古いときに気配を引っ込めるかは戦略が決めます)。
- 毎分 tick に待たされて回が飛んだときも、指値は置いたままで、次に動いた回の値段で判定します。
- **paper だけ**です。本番で板に指値を置く・取り消す・約定を照合する仕組みはありません (`docs/ops.md`)。
- バックテストは足ごとの版と同じ判定 (気配は次の足 1 本、足の始値で post-only、高値・安値で約定) のままです。高頻度の動きとは数え方が違います。

> テスト (`tests/test_fast.py`、通信なし) で確かめました。サーバーの上で実際の値段を相手に動かしてはいません。
> systemd の上 (`systemctl reload`、`setup-bot-server.sh` の「読み直しか再起動か」の判断) は実機で確かめていません。
> 最初に `bots/` だけの変更を入れるときは、スクリプトの出力と `journalctl -u trade-bot@paper` の `reloaded: build ...` を見てください。

## live を VPS で動かす前に

1. **live にする bot を決める。** `deploy` に `"live"` がある bot が全部動きます。ここは人間が決めてください。
2. Binance の API キーを作る: **出金権限なし、VPS の固定 IP に制限。**
3. live を足して実行し、鍵を書く:
   ```bash
   sudo MODES="paper live" bash /opt/trade-bot-factory/deploy/setup-bot-server.sh
   sudo nano /etc/trade-bot/live.env      # ADMIN_TOKEN, WEBHOOK_URL, BINANCE_API_KEY, BINANCE_API_SECRET
   sudo systemctl restart trade-bot@live
   cd /opt/trade-bot-factory && sudo -u tradebot /opt/trade-bot-venv/bin/python -m tbf.server check --mode live --net   # Binance に届くか
   ```

`MODES` は一度指定するとサーバーが覚えます (`/etc/trade-bot/modes`)。以後の更新 (手動・自動) は省略しても paper と live の両方が対象です。
live を外すときは、手仕舞ってから `sudo systemctl disable --now trade-bot@live` し、`MODES=paper` で実行し直します。

## バックアップ

口座・約定・資産推移は sqlite ファイル 1 つです。巻き戻しの仕組みは無いので、自分で取ります:

```bash
sudo -u tradebot sqlite3 /var/lib/trade-bot-live/bot.sqlite ".backup /var/lib/trade-bot-live/backup.sqlite"   # apt install sqlite3
```

サーバーごと失うことに備えるなら、AWS のスナップショット (EBS / Lightsail) を定期的に取ってください。

## アビトラのシャドーモードと同じサーバーに置く

`deploy/setup-server.sh` (アビトラ) と同じ `/opt/trade-bot-factory` を使います。どちらかのスクリプトで更新するとコードは両方変わり、
再起動されるのは実行したスクリプトのサービスだけです。
