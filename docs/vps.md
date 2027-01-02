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

各 mode の bot 候補は、初回 tick 前にも全 bot が出す `tbf_bot_errors_1h` のラベルから取得します。
選択期間にデータがあれば停止済みの bot も候補に残ります。
自動更新で main が反映されると、Grafana はダッシュボード JSON を 30 秒ごとに確認します。
開いた画面の候補やレイアウトが古い場合はページを再読み込みしてください。
`grafana/provisioning/` の変更時は稼働中の Grafana を再起動し、
`docker-compose.vps.yml` の変更時は Grafana コンテナを再作成します。

資産・リターン・ドローダウン・持ち高などの推移をグラフで見るなら、同じサーバーに Grafana を置きます
(`deploy/monitoring/docker-compose.vps.yml`)。bot の数字を 1 分ごとに集めて 90 日ぶん保存します。
メモリは 2GB あると安心です (1GB だと bot と合わせてぎりぎり)。

先に `/etc/trade-bot/<mode>.env` に `ADMIN_TOKEN` を設定して、bot を再起動しておきます。サーバーで:

```bash
sudo apt-get install -y docker.io docker-compose-v2
cd /opt/trade-bot-factory/deploy/monitoring
sudo mkdir -p secrets
openssl rand -base64 24 | sudo tee secrets/grafana_admin_password      # Grafana の admin のパスワード (控えておく)
sudo chmod 600 secrets/grafana_admin_password
sudo chown 472 secrets/grafana_admin_password      # コンテナの中の Grafana のユーザー
sudo bash /opt/trade-bot-factory/deploy/setup-bot-server.sh     # 見張り先とトークンを作る (下)
sudo docker compose -f docker-compose.vps.yml up -d
```

**手でやるのはこの最初の 1 回だけです。** 何を見張るかは、サーバーの更新 (`setup-bot-server.sh`。自動更新も同じ) のたびに、
このサーバーで実際に動かしているものから作り直されます:

- 見張り先 (`prometheus/targets/`): 動かしている mode の bot と、常駐の道具 (下の「常駐の道具」) の全部。
  live を動かしていなければ live は空になるだけで、設定を書き換える必要はありません。Prometheus は自分で拾います
- bot の数字を読むトークン (`prometheus/secrets/`): `/etc/trade-bot/<mode>.env` の `ADMIN_TOKEN` から写します。
  `ADMIN_TOKEN` を変えたら、bot を再起動したあと `setup-bot-server.sh` を流してください (次の更新でも追従します)
- アラートと設定 (`prometheus/*.yml`) の変更: Prometheus に合図を送って読み直させます (止めません)
- ログ送り (`alloy/config.alloy`) の変更: 動いていれば Alloy を起動し直します
- ダッシュボード (`grafana/dashboards/`): Grafana が自分で読み直します。新しい bot は、数字が出始めれば同じダッシュボードに並びます

手元から:

```bash
ssh -L 3000:127.0.0.1:3000 ubuntu@<サーバー>      # http://localhost:3000  (admin / 上のパスワード)
```

ダッシュボードは最初から入っています (フォルダ「trade-bot-factory」)。まず「Bot 一覧」を開き、表の名前を押すと個別ページに移ります。
どのページも右上から行き来できます。数字が出るまで 1〜2 分かかります。

| ページ | 出るもの |
|---|---|
| Bot 一覧 | bot の比較表、保有中のポジション、リターンとドローダウンのグラフ、常駐の道具の一覧。`mode` で本番 (`live`) と `paper` を絞り込める。本番と paper の金額は足さない |
| Bot 個別 | 専用ページが無い bot (btc_trend_funding_throttle・btc_vol_breakout・x2_multicoin など) を 1 つ選んで見る (資産・ドローダウン・持ち高・約定の履歴・約定の質・ログ)。上の `mode` と `bot` で切り替える。新しい bot も自動で選べる |
| alt_pump_follow | 上は共通の数字。下に、いま持っているポジション、終わったポジションの履歴 (in と exit の時刻・価格、手数料を引いた損益)、届いた通知・見張り中の銘柄・買わなかった理由と、約定の履歴・約定の質・ログ |
| monpump (paper) | 監視対象 (タグの日時・残り)、保有の明細 (建値・現在値・逆指値・含み損益)、資産、決済の成績、ログ |
| 価格差 bot (paper) | gap-paradex・gap-reya・gap-nado・gap-edgex・gap-extended・gap-hyperliquid・gap-aster の比較表と、7 つの主口座の保有一覧 (ポジションごとの含み損益つき)。bot 名を押すと、個別の損益、終わったポジションの履歴 (in と exit の時刻・価格・損益)、両脚の持ち高、指値に近い順、5 分ごとの最短距離が切り替わる。Aster は ±5.5%・±6% も比較 |
| Paradex 詳細 | gap-paradex の接続状況、板の欠け、約定・ヘッジの件数、未決済の持ち高と印。旧 pdxgap の URL を使用 |
| lstdip (paper) | チェーンごとの 3 つの口座 (資金 1 つ、一度に 1 つ) の成績、見張りの記録とログ |
| alusd-paper | 約8,381 alUSD を2経路と4経路で売る見積もり、ガス代を引いた手取りの差、直近の日次判定と失敗理由 |
| redeem-paper | 直接償還の5経路の見送り理由、費用後の見込み、保有、合図と決済の回数、ETH・BTC 別の決済損益 |
| rotation-paper | 8 stETH を mETH に乗り換えるときの割引率、償還待ち、保有を続けた場合との差 |
| 監視の状態 | 数字の収集の成否、cron の所要時間と遅れ、動いている build、管理外の持ち高 |

「Bot 一覧」下部の「常駐の道具」で上記3つの名前を押すと、それぞれのページを開けます。「応答あり」は Prometheus が監視データを取得できたことを示します。見積もりの更新は最終観測と直近の失敗を見比べてください。

- [alUSD と乗り換え](exitpaper.md)は最後に成功した観測を表示します。その後に失敗があった場合、または観測から alUSD で35分、乗り換えで3分が経過した場合、現在の価格の欄は空欄になります。日次判定は最後に再確認できた日付と一緒に見てください。
- [直接償還](redeempaper.md)は5経路のうち最も古い観測時刻を上部に表示します。個別の読取失敗も観測に含むため、表で経路別の判定と理由を確認してください。費用後見込は各経路の観測から3分間だけ表示します。
- これらは仮想取引と見積もりの記録です。回数と決済損益は台帳の累計です。alUSD の手取りの差は利益に含めず、mETH の直接償還と乗り換えで同じ機会を二重に数えないでください。

「Bot 一覧」の比較表のすぐ下にある「保有中のポジション」は、数量が 0 でないものを bot・銘柄別に表示します。列のフィルターで bot や銘柄を絞り、bot 名を押すと詳細を開けます。運用から外れた bot に残る保有には「管理外」と付き、名前を押すと「監視の状態」が開きます。

個別ページの「いまの持ち高」も、買い・売りと数量を分けて表示します。価格差 bot は指値側と Binance 側が別の行です。銘柄は指値側の名前で揃え、`@` の後ろが保有先です。比較表の持ち高は両側で 1 銘柄と数えます。表は選択期間の終点で Prometheus が取得できた保有です。現在を見るときは終点を `now` にしてください。収集は 1 分ごとで、データが取れない間も行が消えるため、空欄のときは収集状況も確認してください。

一覧の「リターンの比較」は、選んだ期間の始まりを 0% にそろえます。始めた時期が違う bot は「記録の日数」と合わせて見てください。
ページの分け方: 戦略が同じで会場などが違うだけの bot (価格差 bot の 3 つ、lstdip の 3 チェーン) は 1 ページで切り替え、戦略が違って、その bot だけの数字 (下部に置くもの) がある bot は専用ページを作ります (Grafana は選んだ bot によってパネルを隠せないため)。固有の数字がまだ無い bot は「Bot 個別」で切り替えて見ます。中身が同じページは増やしません (ページの一覧が混むため)。
個別のページは、上がどの bot にも共通の数字 (状態・資産・期間別のリターン・ドローダウン・エラー・持ち高。同じ並び)、「ここから下は…」の段より下がそのページだけの数字です。lstdip は上の「上に表示する bot」でチェーンを選びます。
bot や常駐の道具を足したときは、既存のどれかと同じ戦略ならそのページの切り替えに足し、違う戦略で固有の数字があるなら専用ページ (`<bot>.json`) を作ります。専用ページは上部に共通のパネルを同じ形で置き、タグ `trade-bot-factory` を付け、一覧の「bot の比較」「保有中のポジション」(道具なら「常駐の道具」) のリンク先に足します (テストが見ています)。専用ページを作るまでの間、共通の仕組みで動く bot は「Bot 個別」で見られます。
右上は「一覧」「ページを選ぶ」「監視の状態」の 3 つです。「ページを選ぶ」は、タグ `trade-bot-factory` の付いたページを全部並べるプルダウンです。
ダッシュボードの `uid` は消さずに使い回します (`disableDeletion` なので、消すと古いページが Grafana に残る)。ページのファイルを消したときは、残った古いページを Grafana の画面 (Dashboards の一覧) から手で消します。
以前のブックマークは、`/d/trade-bot-factory` が一覧、`/d/trade-bot-factory-paper` が Bot 個別を開きます。
Prometheus と Grafana のコンテナそのもの (`docker-compose.vps.yml` の版など) を変えたときだけは、手で `up -d` し直します
(更新は、動いている Prometheus に読み直しの合図を送るだけで、コンテナを起動・作り直しはしません)。
Grafana も `127.0.0.1` でしか待ち受けないので、ファイアウォールは SSH のみのままです。出先から見たいときは次の節。
アラートの一覧は `-L 9090:127.0.0.1:9090` も付けて http://localhost:9090/alerts (中身は `docs/ops.md`)。

### ログを流しながら見る

bot のログ (`journalctl -u trade-bot@paper -f` で見えるもの) も Grafana で見られます。同じ `up -d` で
Loki (ログの保存、30 日) と Alloy (journald を読んで Loki に送る) が一緒に立ち上がります。
送るのは `trade-bot*`・`delistwatch`・`monpump-paper`・`gap-paradex`・`lstdip-*`・`arb-shadow` の unit だけです。

1. 左のメニューの Explore → 上のデータソースを「Loki」にする
2. クエリに `{unit="trade-bot@paper.service"}` と入れる (全部なら `{job="systemd"}`)
3. 右上の「Live」を押すと、新しい行が流れてくる

文字で絞るなら `{unit="trade-bot@paper.service"} |= "fill"`、エラーだけなら `{job="systemd"} |~ "(?i)error|traceback"`。
bot は全部 stdout に書くので、journald の重要度 (priority) では分けられません。

Loki と Alloy はコンテナを足す変更なので、自動更新では立ち上がりません。入れるとき (と版を上げたとき) は
もう一度 `sudo docker compose -f docker-compose.vps.yml up -d` を打ちます。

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
   sudo tailscale serve --bg --https=8443 3000   # https://<サーバーの名前>.<網の名前>.ts.net:8443 → サーバー内の Grafana
   # 443 番 (番号なし) は使わない。通知の受け口を Funnel で外に出すとき、443 番にあるものは全部公開されるため
   sudo tailscale serve status            # 出している URL を確認
   ```
   初回は「HTTPS を有効にしてください」と URL が出ることがあります。開いて有効にしてから、もう一度実行します。
4. Tailscale をつないだ端末のブラウザで、`serve status` に出た URL を開く (admin / Grafana のパスワード)

- **`tailscale funnel` を手で使わない。** 名前は似ていますが、こちらはインターネット全体に公開します。使うのは `serve` だけです。
  例外は通知の受け口だけで、`SIGNAL_FUNNEL=on` (下の「外のアラートを受けて売買する bot」) が確かめながら出します。
- **Grafana のパスワードは残す。** 端末を失くしたときの二重の鍵です。失くした端末は Tailscale の管理画面から外します。
- **サーバーの鍵の期限を切らさない。** Tailscale の端末は既定で数か月ごとに再ログインが要ります。
  サーバーは管理画面で「Disable key expiry」にしておくと、ある日つながらなくなるのを防げます。
- 止めるとき: `sudo tailscale serve reset`
- bot のダッシュボードも同じやり方で出せます (`sudo tailscale serve --bg --https=10000 8787` → `https://<同じ名前>:10000/`)。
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

## 常駐の道具 (`deploy/services/`)

bot (`bots/`) のほかに、ずっと動かしておく道具 (Paradex の離した指値のペーパー運用 `gap-paradex` など) も、**main に入れるだけでサーバーで起動し、
Grafana に出ます**。`setup-bot-server.sh` が更新のたびに、`deploy/services/*.service` を全部入れて起動するためです。

- 足す: `deploy/services/<名前>.service` を置く。消す: そのファイルを消す (次の更新で止めて外します)
- 鍵が要る道具は、ひな形 `deploy/services/<名前>.env` (値は書かない) を置く。サーバーに `/etc/trade-bot/<名前>.env` が
  無ければそのまま置かれるので、サーバーで値を書いて `sudo systemctl restart <名前>`。
  **鍵を書くことだけは、サーバーの上で人がやります** (リポジトリには入れられないため)
- Grafana に出す: 道具が `127.0.0.1:<番号>/metrics` に数字を出し、unit の先頭に `# tbf-metrics-port: <番号>` と書く。
  それだけで Prometheus の見張り先に入ります (`job` と `service` のラベルが道具の名前になる)。止まれば `ServiceDown` のアラートが出ます。
  グラフは `deploy/monitoring/grafana/dashboards/` に、アラートは `prometheus/alerts.yml` に足す
- 名前を変える・分ける: 新しい unit の先頭に `# tbf-replaces: <前の名前>` と書くと、サーバーの `/etc/trade-bot/<前の名前>.env` を写し、
  前の名前が `SERVICES_OFF` にあれば新しいほうも動かしません。記録の引き継ぎは道具ごとに用意します (例: `lstdip-*`)
- 入れ替える前のチェック: unit の先頭に `# tbf-precheck: <python の引数>` と書くと、通らない版では入れ替えません (動いているものは前の版のまま)
- このサーバーでだけ動かさない: `sudo SERVICES_OFF="<名前> <名前>" bash /opt/trade-bot-factory/deploy/setup-bot-server.sh`
  (サーバーが覚えます。戻すときは `SERVICES_OFF=""`)
- 道具は更新のたびに再起動されます。bot とは独立で、道具の起動に失敗しても bot の更新は戻しません (警告だけ)
- 決まりごとは `tests/test_deploy_services.py` が見ています (番号の重なり・ひな形の有無・チェックが鍵なしで通るか)

アビトラのシャドーモード (`deploy/arb-shadow.service`) は別のスクリプト (`deploy/setup-server.sh`) のままで、この仕組みには入っていません。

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
- **設置の手順 (`deploy/setup-bot-server.sh`) が変わる版は、新しい版の手順で入ります。** 取り込んだあとでスクリプトが
  変わっていたら、新しい方で最初からやり直します。この仕組みを知らない古い版から上がるときだけは、古い手順で入ったあと、
  次の見回り (5 分後) にもう一度流します (bot がもう一度再起動します)。
- **手動で版を指定して戻したとき** (`REF=<commit>`) は、main が次に進むまで自動更新は保留になります。
  直したコミットを main に入れれば、また自動で進みます。
- **GitHub Actions のテストは待ちません。** main に入った時点で更新します。テストは PR の CI で通してからマージしてください。
- **live に承認を挟む仕組みはありません。** live を対象にしていれば、main へのマージがそのまま live の更新です
  (順番は paper → live で、paper で新しい版の動作を確認できなければ live には進みません)。
  承認を挟みたい場合は、自動更新を使わず手動で更新してください。

## 依存を足す

サーバーは、リポジトリの `requirements.txt` (版とハッシュを固定した一覧) を venv (`/opt/trade-bot-venv`) に入れて、その Python で動きます。
足すとき:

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
    return None                    # 戻り値は普通の bot と同じ (目標の持ち高比率 / None)

bot = Bot(id="my_fast_bot", instruments={"main": perp("BTC")}, interval=5, timeframe="1m", lookback=50, ...)
```

動き方:

- `interval` 秒ごと (時刻を `interval` の倍数に揃える) に、いまの値段を取り、監視 (DD・日次損失・連敗 → 停止) をして、戦略を呼びます。
- 足とファンディングは、`timeframe` の**確定足が変わったときだけ**取り直します。資産推移 (equity) の点も足 1 本に 1 点です。
- 口座を DB に書くのは、約定したときと `ctx.state` が変わったときだけです。`ctx.state` を毎回書き換える戦略は毎回書くことになります。
- 同じエラーの記録と通知は 60 秒に 1 回までです。
- ダッシュボード・API・停止と再開・日次レポートは普通の bot と同じです。毎分 tick はこの bot を動かしません。

制限と注意:

- **`interval` は 1 秒以上。** 発注 ID が秒単位のためです。
- **気配 (`Decision.quotes`) は未対応**です。返すとエラーになります。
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
> systemd の上 (`systemctl reload`、`setup-bot-server.sh` の「読み直しか再起動か」の判断) は実機で確かめていません。
> 最初に `bots/` だけの変更を入れるときは、スクリプトの出力と `journalctl -u trade-bot@paper` の `reloaded: build ...` を見てください。

## 外のアラートを受けて売買する bot (通知の受け口)

外で動かしているアラート (TradingView のインジケーターなど) を bot に渡す入口です。

```bash
curl -X POST "http://127.0.0.1:8787/api/signals/alt_pump_follow?token=<SIGNAL_TOKEN>" -d '{"symbol": "DOGEUSDT", "price": 0.123}'
# -> {"ok": true, "symbol": "DOGE", "tradable": true}
```

- 本文は JSON (`symbol`。`ticker` / `instId` / `coin` / `pair` でもよい) を勧めます。ただの文字なら、1 語だけ (`DOGE`) か、
  `DOGEUSDT` のように銘柄の形をした語を含む文 (`Pump alert DOGEUSDT +5%`) を受けます。文の中の裸の通貨名は読みません
  (`Pump alert DOGE` は 400。`Pump` を PUMP と読み違えないため)。本文なしで `?symbol=DOGE` でも受けます。`DOGEUSDT`・`DOGE-USDT-SWAP`・`OKX:DOGEUSDT.P` などは通貨名 (`DOGE`) にそろえます。
  TradingView なら、アラートのメッセージを `{"symbol": "{{ticker}}", "price": {{close}}}` にします。
- 受け口は**貯めるだけ**で、売買はしません。bot が次に動く回 (高頻度 bot なら `interval` 秒以内。`alt_pump_follow` は 1 分以内) に `ctx.signals` で戦略へ渡します。
  渡すのは 1 回だけです。bot が止まっていた間の通知もまとめて渡るので、古いものは戦略の側で捨てます
  (`alt_pump_follow` は `watch_days` より古い通知では見張りを始めません)。
- bot が扱わない銘柄の通知も記録は残ります (`"tradable": false`)。`alt_pump_follow` は銘柄を絞らないのでいつも `true` で、
  OKX の USDT 無期限に無い銘柄だったときは `skipped` に `unknown` が残ります。届いた通知は `GET /api/bots/<id>/signals` か、
  `sqlite3 /var/lib/trade-bot/paper.sqlite "SELECT * FROM signals ORDER BY id DESC LIMIT 20"` で見られます。
- **トークン**: `/etc/trade-bot/<mode>.env` に `SIGNAL_TOKEN` を書くと、この受け口はそのトークン (か `ADMIN_TOKEN`) が無いと通りません。
  `SIGNAL_TOKEN` で通るのはこの受け口だけなので、アラートの送り元に渡すのはこちらにします
  (`ADMIN_TOKEN` を渡すと bot の停止・再開までできてしまいます)。
  `SIGNAL_TOKEN` が無いときは `ADMIN_TOKEN` で守られ、両方無いと届く相手なら誰でも通知を入れられます。
  **`SIGNAL_TOKEN` はこの受け口しか守りません。** 外へ開けるなら `ADMIN_TOKEN` も必ず設定します (無いと停止・再開の API が誰でも通ります)。
- **外 (TradingView など) から受けるとき**: サーバーは `127.0.0.1` でしか待ち受けないので、Tailscale Funnel で
  この受け口**だけ**を外に出します。Tailscale を入れてログインし (上の「出先から見る」)、`SIGNAL_TOKEN` を書いてから:
  ```bash
  echo "SIGNAL_TOKEN=$(openssl rand -hex 24)" | sudo tee -a /etc/trade-bot/paper.env && sudo systemctl restart trade-bot@paper
  sudo SIGNAL_FUNNEL=on bash /opt/trade-bot-factory/deploy/setup-bot-server.sh     # 止めるとき: SIGNAL_FUNNEL=off
  ```
  出るのは `https://<サーバーの名前>.<網の名前>.ts.net/api/signals/...` だけで、ダッシュボードや停止・再開の API は外から見えません。
  設定は Tailscale が覚えるので、実行は 1 回で済みます (更新や自動更新では触りません)。
  TradingView の Webhook URL は `https://<その名前>/api/signals/alt_pump_follow?token=<SIGNAL_TOKEN>` です。
  - TradingView は 443 番にしか送れないので 443 を使います。Funnel は 443 で出しているもの全部を公開するため、
    **443 にほかのもの (以前の手順 `tailscale serve --bg 3000` で出した Grafana など) があると、スクリプトは出さずに止まります。**
    その場合は Grafana を別の番号へ移してからやり直します (`sudo tailscale serve reset && sudo tailscale serve --bg --https=8443 3000`)。
  - `SIGNAL_TOKEN` が無い・短いときも止まります。初回は Tailscale の管理画面で Funnel を許可するよう URL が出ることがあります。
  - アラートを同じサーバーか Tailscale の中で動かすなら、これは要りません。

  > `SIGNAL_FUNNEL` は実機で確かめていません (書式の確認とコードを読んだだけ)。`tailscale funnel` の書き方と
  > `tailscale serve status --json` の形は版で変わることがあるので、最初の実行では出力と `tailscale funnel status` を見てください。

`bots/alt_pump_follow` はこの受け口を使う bot です (OKX 無期限先物、paper)。TradingView のインジケーターの点灯を受け、
数日見張って、日足で上げた翌日にロングします (判断は日足、損切りは 1 分ごと)。本物の通知の履歴が無いので
戦略そのものはバックテストできません。paper で動かして、`signals` と `fills` の記録から成績を見ます。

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

### 常駐サービスの共通メトリクス

新しい unit に `# tbf-metrics-port: 番号` を書き、同じ番号の localhost で
`/metrics` を公開します。Prometheus が付ける `up`・`scrape_samples_scraped`・
`scrape_duration_seconds` で「監視の状態」と「Bot 一覧」の道具の表に自動追加されます。収集成功だけでは売買の正常性は分かりません。

売買成績を出せる場合は cron と同じ `mode` と一意の `bot` ラベルで
`tbf_bot_errors_1h`（0 件でも必須）、`tbf_bot_running`、`tbf_bot_equity_usd`、
`tbf_bot_return_ratio`、`tbf_bot_drawdown_ratio`（下落幅を正の比率で表す）を出します。
建玉は `tbf_bot_position_qty` に `instrument` を付けます。
bot の名前は種類を頭に付けます (`gap-<取引所>`・`lstdip-<チェーン>`)。名前順に並べると同じ種類が固まります。サーバーの記録の場所 (`/var/lib/trade-bot-*`) は、改名の前の名前のままです。
価格差 bot (gap-paradex・gap-reya・gap-nado・gap-edgex・gap-extended・gap-hyperliquid・gap-aster)・monpump・lstdip はサービスのまま「Bot 一覧」の比較表に載せます。価格差 bot の名前を押すと「価格差 bot (paper)」がその bot を選んだ状態で開きます。monpump と lstdip はそれぞれの専用ページを開きます。
gap-aster と gap-hyperliquid の記録と比較条件は [Aster と Hyperliquid](astergap.md) にまとめています。
Reya・Nado・edgeX・Extended の bot は [取引所ごとの価格差 bot](dexgap.md) にまとめています。
gap-paradex の期間別リターンと評価額の計算方法は [gap-paradex の paper 口座](pdxgap.md#paper-の仮想元本と成績) を参照してください。
monpump は直近 180 秒に poll が完了していれば稼働中とし、エラー件数は起動後の直近 1 時間分です。
日次リターンは未取得のため空欄です。
