# VPS (AWS など) で bot を動かす

Cloudflare Workers の代わりに、常時起動のサーバー 1 台で同じ bot を動かせます。
中身 (`tbf/worker/`) は Cloudflare と同じで、入口だけが違います。

| | Cloudflare | VPS |
|---|---|---|
| 入口 | `worker/entry.py` | `python -m tbf.server` |
| DB | D1 | sqlite ファイル (`/var/lib/trade-bot-<mode>/bot.sqlite`) |
| 毎分の実行 | cron | サーバー内のループ (毎分 0 秒) |
| 設定・鍵 | wrangler の vars / secrets | `/etc/trade-bot/<mode>.env` (root だけ読める) |
| デプロイ | main へのマージで自動 | サーバーでスクリプトを実行 (手動) |
| 外に出る IP | 共有で毎回変わる | 固定にできる (取引所の鍵を IP で制限できる) |

**先に知っておくこと**

- **DB は Cloudflare と別**です。VPS の bot は `capital` からの新しい口座で始まり、Cloudflare 側の成績・持ち高は引き継ぎません。
- **同じ bot を Cloudflare と VPS の両方で live にしない。** 同じ取引所口座に二重に発注します。
  live を VPS に移すなら、Cloudflare 側を手仕舞って止めてから (手順は下)。paper は両方で動かして構いません。
- main にマージしても VPS は更新されません。更新はサーバーでスクリプトを実行したときだけです。

## AWS で用意するもの

- **サーバー**: Lightsail か EC2 の一番小さいもので足ります (1 vCPU / 1GB)。OS は **Ubuntu 24.04** (Python 3.12 が要る)。
  依存は標準ライブラリだけなので ARM (t4g) でも動きます。**作成時に SSH 公開鍵を登録**する。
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

以後の更新も `MODES="paper live"` を付けます (付けないと paper だけ更新され、コードは共通なので live は次の再起動で新しい版になります)。

## バックアップ

口座・約定・資産推移は sqlite ファイル 1 つです。D1 のような巻き戻しは無いので、自分で取ります:

```bash
sudo -u tradebot sqlite3 /var/lib/trade-bot-live/bot.sqlite ".backup /var/lib/trade-bot-live/backup.sqlite"   # apt install sqlite3
```

サーバーごと失うことに備えるなら、AWS のスナップショット (EBS / Lightsail) を定期的に取ってください。

## アビトラのシャドーモードと同じサーバーに置く

`deploy/setup-server.sh` (アビトラ) と同じ `/opt/trade-bot-factory` を使います。どちらかのスクリプトで更新するとコードは両方変わり、
再起動されるのは実行したスクリプトのサービスだけです。
