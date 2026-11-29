# VPS (AWS など) で bot を動かす

Cloudflare Workers の代わりに、常時起動のサーバー 1 台で同じ bot を動かせます。
中身 (`tbf/worker/`) は Cloudflare と同じで、入口だけが違います。

| | Cloudflare | VPS |
|---|---|---|
| 入口 | `worker/entry.py` | `python -m tbf.server` |
| DB | D1 | sqlite ファイル (`/var/lib/trade-bot-<mode>/bot.sqlite`) |
| 毎分の実行 | cron | サーバー内のループ (毎分 0 秒) |
| 設定・鍵 | wrangler の vars / secrets | `/etc/trade-bot/<mode>.env` (root だけ読める) |
| デプロイ | main へのマージで自動 (GitHub Actions) | サーバーでスクリプトを実行。自動更新を有効にすれば、サーバーが main を見に行って更新 |
| 外に出る IP | 共有で毎回変わる | 固定にできる (取引所の鍵を IP で制限できる) |

**先に知っておくこと**

- **DB は Cloudflare と別**です。VPS の bot は `capital` からの新しい口座で始まり、Cloudflare 側の成績・持ち高は引き継ぎません。
- **同じ bot を Cloudflare と VPS の両方で live にしない。** 同じ取引所口座に二重に発注します。
  live を VPS に移すなら、Cloudflare 側を手仕舞って止めてから (手順は下)。paper は両方で動かして構いません。
- 既定では、main にマージしても VPS は更新されません。自動更新を有効にすると、**main へのマージが VPS の更新にもなります** (下の「自動更新」)。

## AWS で用意するもの

- **サーバー**: Lightsail か EC2 の一番小さいもので足ります (1 vCPU / 1GB)。OS は **Ubuntu 24.04** (Python 3.12 が要る)。
  依存は標準ライブラリだけなので ARM (t4g) でも動きます。**作成時に SSH 公開鍵を登録**する。
- **固定 IP**: live で使うなら付ける (EC2 は Elastic IP、Lightsail は静的 IP)。Binance の API キーをこの IP に制限するため。
- **ファイアウォール** (セキュリティグループ): 入ってくる通信は **SSH (22) を自分の IP からだけ**。
  ダッシュボードのポートは開けません (SSH トンネルで見る)。
- **リージョン**: **US は避ける。** Binance は US の IP に 451 を返します (`docs/market-data.md`)。
  それ以外のリージョンから届くかは、設置後に `check --net` で確かめます (下)。

## Lightsail で作る (おすすめ)

AWS の中では Lightsail が一番手間が少ないです (料金が月額固定、固定 IP が無料で付く、設定が 1 つの画面で済む)。
画面の文言は変わることがあるので、見当たらなければ近い名前のものを探してください。

1. **インスタンスを作る** ([Lightsail のコンソール](https://lightsail.aws.amazon.com/) → 「インスタンスの作成」)
   - リージョン: **東京** (US は選ばない)
   - プラットフォーム: Linux/Unix、設計図: 「OS のみ」→ **Ubuntu 24.04 LTS**
   - SSH キー: 既定のキーを使う (秘密鍵をダウンロードしておく) か、自分の公開鍵をアップロードする
   - プラン: **メモリ 2GB** (Grafana も置くなら。bot だけなら 1GB でも足りる)
2. **固定 IP を付ける** (インスタンスの「ネットワーキング」→「静的 IP の作成」→ このインスタンスにアタッチ)。
   付けないと、止めて起動し直したときに IP が変わります。アタッチしている間は無料です。
3. **ファイアウォールを絞る** (同じ「ネットワーキング」の画面)
   - 最初から開いている **HTTP (80) のルールを消す** (IPv4 と IPv6 の両方)
   - SSH (22) は残す。できれば「IP アドレスに制限」で自分の IP だけにする
     (出先から入れなくなるのが困るなら、あとで Tailscale 経由にする。下の「出先から見る」)
4. **SSH で入る** (ユーザー名は `ubuntu`)
   ```bash
   chmod 600 ~/Downloads/LightsailDefaultKey-ap-northeast-1.pem
   ssh -i ~/Downloads/LightsailDefaultKey-ap-northeast-1.pem ubuntu@<固定 IP>
   ```
   コンソールの「SSH を使用して接続」(ブラウザ) でも入れますが、SSH を自分の IP に絞ると使えなくなります
   (ファイアウォールのルールに、ブラウザからの接続を許す項目があればそれを有効にする)。
5. 次の「設置 (paper)」に進む
6. **自動スナップショットを有効にする** (インスタンスの「スナップショット」)。サーバーごと失ったときの備えです。

以後、この文書の `ssh ... ubuntu@<サーバー>` は、`-i <秘密鍵>` を付けて同じように読み替えてください。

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
sudo nano /etc/trade-bot/paper.env        # ADMIN_TOKEN, WEBHOOK_URL など (Cloudflare の secrets と同じ名前)
sudo systemctl restart trade-bot@paper
cd /opt/trade-bot-factory && sudo -u tradebot python3 -m tbf.server check --mode paper --net   # 価格の取得元に届くか
```

## 見る

```bash
systemctl status 'trade-bot@*'
journalctl -u trade-bot@paper -f
curl -s http://127.0.0.1:8787/healthz                 # サーバーの中から (paper は 8787、live は 8788)
ssh -L 8787:127.0.0.1:8787 ubuntu@<サーバー>          # 手元から。http://localhost:8787/ でダッシュボード
```

エンドポイントは Cloudflare と同じです (README の「監視」)。`HEARTBEAT_URL` を設定すると、サーバーごと落ちたことも外から分かります。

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
- bot を消す・`deploy` から外す・別名を変えるときのルールは Cloudflare と同じ (`docs/ops.md`)。持ち高が残っていると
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
- **文書だけの変更では再起動しません** (`*.md`・`docs/`・`.claude/`・`.github/`)。Cloudflare と違い、`deploy/` の変更は反映します。
- **手動で版を指定して戻したとき** (`REF=<commit>`) は、main が次に進むまで自動更新は保留になります。
  直したコミットを main に入れれば、また自動で進みます。
- **GitHub Actions のテストは待ちません。** main に入った時点で更新します。テストは PR の CI で通してからマージしてください。
- **live に承認を挟む仕組みはありません。** live を対象にしていれば、main へのマージがそのまま live の更新です
  (順番は paper → live で、paper で新しい版の動作を確認できなければ live には進みません)。
  承認を挟みたい場合は、自動更新を使わず手動で更新してください。

## live を VPS で動かす前に

1. **Cloudflare 側の live を先に片付ける。** 動かしたい bot を Cloudflare の live で手仕舞って止め、
   `deploy` の扱いを決める (bot の `deploy` は Cloudflare と VPS で共通なので、`"live"` を残すと Cloudflare でも動きます)。
   ここは人間が決めて実行してください。
2. Binance の API キーを作る: **出金権限なし、VPS の固定 IP に制限。**
3. live を足して実行し、鍵を書く:
   ```bash
   sudo MODES="paper live" bash /opt/trade-bot-factory/deploy/setup-bot-server.sh
   sudo nano /etc/trade-bot/live.env      # ADMIN_TOKEN, WEBHOOK_URL, BINANCE_API_KEY, BINANCE_API_SECRET
   sudo systemctl restart trade-bot@live
   cd /opt/trade-bot-factory && sudo -u tradebot python3 -m tbf.server check --mode live --net   # Binance に届くか
   ```

`MODES` は一度指定するとサーバーが覚えます (`/etc/trade-bot/modes`)。以後の更新 (手動・自動) は省略しても paper と live の両方が対象です。
live を外すときは、手仕舞ってから `sudo systemctl disable --now trade-bot@live` し、`MODES=paper` で実行し直します。

## バックアップ

口座・約定・資産推移は sqlite ファイル 1 つです。D1 のような巻き戻しは無いので、自分で取ります:

```bash
sudo -u tradebot sqlite3 /var/lib/trade-bot-live/bot.sqlite ".backup /var/lib/trade-bot-live/backup.sqlite"   # apt install sqlite3
```

サーバーごと失うことに備えるなら、AWS のスナップショット (EBS / Lightsail) を定期的に取ってください。

## アビトラのシャドーモードと同じサーバーに置く

`deploy/setup-server.sh` (アビトラ) と同じ `/opt/trade-bot-factory` を使います。どちらかのスクリプトで更新するとコードは両方変わり、
再起動されるのは実行したスクリプトのサービスだけです。
