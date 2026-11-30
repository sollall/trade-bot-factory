# trade-bot-factory

`bots/` に **Python** で bot を書いて push するだけで、Cloudflare Workers (Python Workers) 上で動き出す売買 bot の工場です。

- **paper** (ペーパートレード) と **live** (本番) の 2 つの Worker に同じコードをデプロイ
- 各 Worker は毎分 cron で動き、確定足ごとに戦略を実行し、**成績を監視**して閾値を超えたら自動停止 + 通知
- **ローカルでバックテスト** — Cloudflare 上と同じ Python の戦略コード・売買ロジックで検証

```
            ┌──────────── bots/<id>/bot.py ──────────────────┐
            │  bot = Bot(instruments={...}, timeframe=...,    │
            │            strategy=..., deploy=["paper"])      │
            └──────┬──────────────────┬──────────────────────┘
                   │                  │  git push main → GitHub Actions
  python -m tbf.backtest         ┌────┴──────────────┐
   (ローカル・過去データ)          ▼                    ▼
                         trade-bot-paper        trade-bot-live
                         PaperBroker (疑似約定)   取引所ごとの実注文
                         D1: 口座/約定/資産推移     D1: 口座/約定/資産推移
                         └── 監視: DD・日次損失・連敗 → 停止 + Webhook 通知
                         └── ダッシュボード / API / 日次レポート
```

## VPS (AWS など) で動かす

Cloudflare の代わりに、常時起動のサーバーでも同じ bot を動かせます (D1 の代わりに sqlite、cron の代わりに毎分のループ)。
外に出る IP を固定できるので、取引所の鍵を IP で制限できます。詳しい手順と注意は [docs/vps.md](docs/vps.md)。

**動かす** (サーバーに SSH で入って):

```bash
git clone https://github.com/sollall/trade-bot-factory.git /tmp/tbf
sudo bash /tmp/tbf/deploy/setup-bot-server.sh            # 設置して起動 (paper)。更新もこれ
sudo nano /etc/trade-bot/paper.env                         # ADMIN_TOKEN, WEBHOOK_URL など
sudo systemctl restart trade-bot@paper
sudo AUTO_UPDATE=on bash /opt/trade-bot-factory/deploy/setup-bot-server.sh   # 任意: main が進むたびに自動で更新 (5 分おき)
```

Grafana も置くなら [docs/vps.md](docs/vps.md) の「Grafana で見る」(最初の起動は手で行う。自動更新は Grafana を起動・再起動しない)。

**出先から Grafana を見る (Tailscale)** — 自分の端末同士だけがつながる網を作る。AWS のファイアウォールは SSH のみのままでよい:

```bash
# 先に、見るのに使うスマホ・PC に Tailscale のアプリを入れてログインしておく (https://tailscale.com/)
curl -fsSL https://tailscale.com/install.sh | sh   # サーバーに入れる
sudo tailscale up                                  # 表示された URL を開いて、同じアカウントでログイン
sudo tailscale serve --bg 3000                     # Grafana を網の中にだけ出す
sudo tailscale serve status                        # 出ている URL (https://<サーバー名>.<網の名前>.ts.net) を端末のブラウザで開く
```

- **`tailscale funnel` は使わない。** こちらはインターネット全体に公開してしまいます。
- サーバーは Tailscale の管理画面で「Disable key expiry」にしておく (しないと数か月でつながらなくなる)。
- 止めるとき: `sudo tailscale serve reset`。詳しくは [docs/vps.md](docs/vps.md) の「出先から見る」。

**止める** — bot も Grafana も裏で動いているので、**Ctrl+C や SSH を切っても止まりません**:

```bash
sudo systemctl stop trade-bot-update.timer                 # 先に自動更新を止める (残すと main が進んだときに bot が再起動する)
sudo systemctl stop trade-bot@paper trade-bot@live         # bot を止める (サーバーを再起動するとまた動く)
sudo systemctl disable trade-bot@paper trade-bot@live      # 再起動しても動かないようにする
cd /opt/trade-bot-factory/deploy/monitoring && sudo docker compose -f docker-compose.vps.yml down   # Grafana を止める (データは残る)
```

- **bot を止めても持ち高はそのまま残ります。** live で持ち高があるなら、手仕舞うか残すかを先に決めてから止めてください。
- 手元で試すだけなら `python -m tbf.server run --mode paper --db data/bot.sqlite` (http://127.0.0.1:8787/)。これは Ctrl+C で止まります。

## 構成

| 層 | 場所 | 役割 |
|---|---|---|
| 戦略 | `bots/<id>/bot.py` | `bot = Bot(...)` で銘柄・足・パラメータ・リスク上限・戦略関数を定義 |
| 共通コア | `tbf/core/` | 銘柄 (`instrument.py`)、意思決定 (`step.py`)、口座計算 (`portfolio.py`)、注文の計画と執行 (`execution.py`)、成績 (`metrics.py`)、リスク判定 (`risk.py`)、指標 (`indicators.py`) |
| マーケットデータ | `tbf/market/` | 取引所ごとの価格・足・ファンディング (Binance 現物 / Hyperliquid 先物) |
| バックテスト | `tbf/backtest/` | 足 i の確定で判断し足 i+1 の始値で約定 (先読みなし)。ファンディング・清算・本番と同じリスク停止も再現 |
| Worker 本体 | `tbf/worker/` | cron 処理・D1 永続化・ブローカー (paper/live)・通知・ダッシュボード・API |
| Cloudflare 入口 | `worker/entry.py` | D1 / fetch / Request / Response を `tbf.worker` に橋渡しするだけの薄い層 |
| VPS 入口 | `tbf/server/` | sqlite / 毎分のループ / 小さな HTTP サーバーで同じ `tbf.worker` を動かす (`docs/vps.md`) |
| ビルド | `scripts/build_worker.py` | `tbf/`・`bots/`・`entry.py` を `.build/` に集め、bot 一覧 `bot_registry.py` を生成 |

フレームワークは **標準ライブラリだけ** で書かれていて、Cloudflare 上でもローカルでも同じコードが動きます。
戦略関数は「銘柄ごとの目標の持ち高 (資産に対する比率, マイナスはショート)」を返すだけです。
差分の発注、取引所間の資金配分、手数料・スリッページ、ファンディング、証拠金と清算はフレームワーク側が行うので、
1 銘柄のトレンドフォローからデルタニュートラル・ペアトレードまで、同じ形でバックテスト → paper → live に進めます。

## bot の追加

```bash
python scripts/new_bot.py my_bot        # bots/_template からコピー
```

1 銘柄の現物 bot は `symbol` だけで書けます:

```python
# bots/my_bot/bot.py
from tbf import Bot, Context, Decision, Risk
from tbf.core import indicators as ind


def strategy(ctx: Context):
    fast = ind.sma(ctx.closes, ctx.params["fast"])
    slow = ind.sma(ctx.closes, ctx.params["slow"])
    if fast is None or slow is None:
        return None                       # 何もしない (今の持ち高のまま)
    return Decision(1 if fast > slow else 0, reason="sma cross")   # 数値 (0〜1) だけ返してもよい


bot = Bot(
    id="my_bot",                 # ディレクトリ名と同じ (a-z, 0-9, _)
    symbol="BTCUSDT",            # Binance 現物
    timeframe="1h",              # 1m 5m 15m 30m 1h 4h 1d
    lookback=60,                 # 戦略に渡す過去足の本数
    capital=1000,                # この bot に割り当てる資金 (USD)
    deploy=["paper"],            # 検証が済んだら ["paper", "live"]
    risk=Risk(max_drawdown=0.2, max_daily_loss=0.05, max_consecutive_losses=5, flatten_on_halt=True),
    params={"fast": 10, "slow": 50},
    strategy=strategy,
)
```

複数銘柄・先物を使う bot は `instruments` に別名をつけて並べ、別名ごとの比率を dict で返します
(例: `bots/eth_funding_carry/bot.py` — ETH 現物ロング + 先物ショートでファンディングを受け取る):

```python
from tbf import Bot, Context, Decision, perp, spot

def strategy(ctx: Context):
    apr = ctx.funding_apr("perp", 24)                # 直近 24 時間の平均ファンディング (年率 %)
    if apr is None:
        return None
    if ctx.holding("perp").qty == 0 and apr >= 10:
        w = ctx.neutral_weight()                     # 現物代金 + 先物証拠金で資金を使い切る比率
        return Decision(weights={"spot": w, "perp": -w})
    if ctx.holding("perp").qty != 0 and apr <= 2:
        return {}                                    # 書いていない銘柄は 0 = 全部手仕舞い
    return None

bot = Bot(
    id="my_carry",
    instruments={"spot": spot("ETHUSDT"), "perp": perp("ETH")},   # Binance 現物 / Hyperliquid 先物
    timeframe="1h", lookback=24, capital=10_000,
    leverage=3,                  # 先物の想定元本 / 証拠金
    strategy=strategy,
)
```

**戦略の戻り値**: 資産に対する目標の持ち高比率 (+ ロング / - ショート)

| 戻り値 | 意味 |
|---|---|
| 数値 | 主銘柄 (`instruments` の最初) の比率 |
| `{"別名": 比率, ...}` / `Decision(weights=...)` | 複数銘柄。**書いていない銘柄は 0 (手仕舞い)** |
| `Decision(比率, reason=...)` | 理由つき (通知や記録に残る) |
| `None` | 何もしない (今の持ち高のまま) |

現物はロングのみ (0〜1)、先物は ±`leverage` まで。現物の買い代金 + 先物の証拠金 (想定元本 / `leverage`) が資産を超える場合は全体を縮めます。

**`ctx` で使えるもの**

| | |
|---|---|
| 1 銘柄 (主銘柄) | `candles` `closes` `position` (`qty`, `avg_price`) |
| 複数銘柄 | `series(別名)` `closes_of(別名)` `holding(別名)` `weight(別名)` (現在の比率) |
| 先物 | `funding(別名)` (ファンディング履歴) `funding_apr(別名, 時間)` (平均を年率 % で) |
| 共通 | `time` `equity` `cash` `leverage` `neutral_weight()` `params` `state` (実行をまたいで保存される dict) `mode` |
| 気配 | `fills` (前回の実行のあとに約定した気配) |

**銘柄**: `spot("ETHUSDT")` (Binance 現物), `perp("ETH")` (Hyperliquid 無期限先物)。
手数料は (取引所, 種類, 銘柄) ごとの既定値で、`spot("ETHUSDT", fees=Fees(0.00075, 3))` のように上書きできます。
先物の維持証拠金率 `maintenance_margin` (既定 2%) は銘柄の最大レバレッジに合わせて設定してください
(Hyperliquid は「最大レバレッジの逆数の半分」。最大 5 倍のアルトなら 10%)。

**成行と指値**: `order_type="limit"` にすると指値 (メイカー) で出します。`Fees.maker_rate` が
その会場の料率で、**マイナスならリベート** (手数料が現金として戻る)。指値は「戦略が判断に使った値段
(確定足の終値)」に置き、次の足 1 本ぶん待ちます。その間に値段が来なければ `unfilled` の方針に従い、
`"market"` なら足の終値で成行に落とし、`"skip"` なら見送って次の足で置き直します。
バックテストの結果には `limit_orders` / `limit_fallbacks` (成行落ち) が出ます。

**気配 (マーケットメイク)**: 目標比率の代わりに `Decision(quotes={"別名": Quote(bid, ask, notional, through_bps)})` を
返すと、買いと売りの指値を次の足 1 本のあいだ置きます (例: `bots/x2_multicoin/bot.py`)。値段と大きさは戦略が決め、
約定はフレームワークが判定します: 次の足の始値がすでに指値を越えていたら置けず (post-only の拒否)、
次の足が指値を `through_bps` 突き抜けたら置いた値段・メイカー料率で約定。足が終わると気配は消えるので、
戦略が毎回出し直します。約定した気配は次の実行の `ctx.fills` に入ります。先物だけ・**バックテストと paper だけ**
(本番で板に指値を置く仕組みは未実装で、live の Worker は気配を受け取るとエラーにします)。

**価格データの取得元**: `price_source=("coinbase", "BTC-USD")` を渡すと、売買の会場と別のところから
足・価格を取ります。**現物レッグはすべてこの形で Coinbase の USD 建てを使います**
(近似の誤差幅は `tbf/core/instrument.py` のコメント)。理由は 2 つで、国内業者 (`gmo` / `bitbank`) の板は
JPY 建てで `tbf/market/` に取り込みがないこと、Binance は Cloudflare Workers から安定して取れないこと
(`docs/market-data.md`)。取得元を足すときは `tbf/market/` に実装して `MARKET_VENUES` に登録します。

**本番 (live) で発注できるのは今は Binance 現物だけ** です。Hyperliquid の先物は paper まで動きます
(`x2_multicoin` もここで止まっています。足りないものは `docs/ops.md` の「x2_multicoin を本番に出すには」)。
未対応の銘柄を含む bot を `deploy=["live"]` にするとビルド (デプロイ) の時点で止まります。

> Cloudflare 上の Python は Pyodide です。bot では標準ライブラリと `tbf` だけを使ってください
> (numpy / pandas 等を使う場合は pywrangler でのパッケージ同梱が別途必要です)。

### 推奨フロー

1. `python -m tbf.backtest --bot my_bot` で検証
2. `deploy=["paper"]` で PR を作ってマージ → main の paper Worker で実データ検証
3. 良ければ `deploy=["paper", "live"]` にする PR をマージ → 本番稼働 (GitHub Environment の承認を挟める)

詳しくは [docs/ops.md](docs/ops.md)。

## ローカルバックテスト

```bash
uv sync                                                     # 初回のみ (テスト用の pytest を入れる。本体は依存なし)
python -m tbf.backtest --bot sma_cross --from 2025-01-01 --to 2025-07-01
python -m tbf.backtest --bot eth_funding_carry,eth_funding_hedged --days 180   # 同じ期間で並べて比較
python -m tbf.backtest --bot sma_cross --param fast=20 --param slow=100        # パラメータ上書き
python -m tbf.backtest --bot eth_funding_carry --sweep entry_apr=5,10,20 --sweep leverage=2,3,5   # 総当たり
python -m tbf.backtest --bot sma_cross --csv ./data.csv                        # 手持ちデータ (1 銘柄 bot のみ)
```

- 過去データは Binance (現物の足) と Hyperliquid (先物の足・ファンディング) の公開 API から取得し `data/` にキャッシュ。
  Hyperliquid の足は API の制約で直近 5000 本まで (1 時間足なら約 208 日)
- `--param` / `--sweep` のキーは戦略の `params` か bot の設定 (`leverage`, `capital`, `rebalance_band`, `transfer_fee_usd` など)
- 結果は標準出力と `reports/<id>.json`, `reports/<id>.html` (資産曲線・イベント)、複数 bot なら `reports/compare.html`
- 各足で: 前の足で決めた目標まで始値で売買 → 高値 / 安値で先物の清算判定 → 足の間のファンディングを受け払い →
  終値で評価 → リスク判定 → 戦略。戦略が「現状維持」でも、先物口座の実効レバレッジが `leverage` の
  `rebalance_band` 倍を外れたら配分し直します (取引所間の資金移動は 1 回 `transfer_fee_usd`)
- 清算は「その取引所の先物と証拠金を全て失う」とみなし、残った持ち高は次の足で手仕舞います (保守的な近似)
- CSV は `time,open,high,low,close,volume` (time は ms か ISO 文字列)

### ウォークフォワード検証

`--sweep` の総当たりで「全期間で一番良かった設定」を選ぶと、過去に合わせすぎた結果を良く見せてしまいます。
ウォークフォワード検証は、どの時点でも **その先の答えを見ずに** 設定を選んだときの成績を出します。

```bash
python -m tbf.backtest --bot eth_funding_carry --days 200 \
    --sweep entry_apr=5,10,20 --sweep exit_apr=-5,2 \
    --walk-forward 60:20 --objective sharpe
```

1. 期間を「学習 60 日 + 検証 20 日」の窓に分け、20 日ずつずらす
2. 各窓で、学習期間に全組み合わせを試して `--objective` (`sharpe` / `return` / `calmar`) が最も良い設定を選ぶ
3. 選んだ設定で続く検証期間を走らせ、検証期間の成績を資金を引き継いでつなぐ (OOS)

出力の読み方:

- **検証期間をつないだ成績 (OOS)**: 実際に運用していたら得られたはずの成績に近いもの
- **同じ期間・後から見た最良**: 全期間の結果を見てから選んだ設定を、同じ期間で走らせた成績
- **効率** (OOS の年率 / 後から見た最良の年率): 1 に近いほど過去への合わせすぎが小さい。大きく下回るなら、総当たりで見えていた成績は当てにならない
- **選ばれた回数**: 窓ごとに毎回違う設定が選ばれるなら、パラメータが安定していない

結果は `reports/<id>.walkforward.json` / `.html`。各検証期間はノーポジションから始めるため、
窓の切り替わりで建て直しのコストがかかり、OOS はやや保守的 (悪め) に出ます。
Hyperliquid の 1 時間足は直近約 208 日までなので、窓の数を確保するには学習・検証期間を短めにしてください。

## Cloudflare のセットアップ (初回のみ)

```bash
npm install                  # wrangler
npx wrangler login
npm run setup:cloudflare     # D1 (paper/live) を作成し wrangler.toml の database_id を書き換え、migration を適用
```

secrets を登録:

```bash
npx wrangler secret put ADMIN_TOKEN --env paper    # ダッシュボード/API の認証トークン
npx wrangler secret put WEBHOOK_URL --env paper    # Discord / Slack Incoming Webhook (任意)
npx wrangler secret put ADMIN_TOKEN --env live
npx wrangler secret put WEBHOOK_URL --env live
npx wrangler secret put BINANCE_API_KEY --env live     # 出金権限なし・IP 制限推奨
npx wrangler secret put BINANCE_API_SECRET --env live
```

GitHub リポジトリの Settings で:

- Secrets: `CLOUDFLARE_API_TOKEN` (Workers と D1 の編集権限), `CLOUDFLARE_ACCOUNT_ID`
- Environments: `paper` と `live` を作成。`live` に Required reviewers を付けると本番デプロイ前に承認が必要になる。`live` の Deployment branches は `main` だけに制限しておく
- 各 Environment の Variables に `WORKER_URL` (Worker の URL)。デプロイ後の動作確認と自動ロールバックに使う

`wrangler.toml` をコミットして main に push すると `.github/workflows/deploy.yml` が
テスト → paper (持ち高の取り残しチェック → migration → デプロイ → 新しい版の cron 完了を確認、だめなら自動ロールバック) → live (同じ手順)
を行います。デプロイ中も cron は止まりません。詳細と bot を消すときの手順は [docs/ops.md](docs/ops.md)。
手元からデプロイする場合は `npm run deploy:paper` / `npm run deploy:live`。

## 監視

各 Worker は毎分すべての bot について:

- 現在価格で資産を評価し、ピーク・日初資産を更新
- `risk` の上限 (最大ドローダウン / 日次損失 / 連敗数) を超えたら **停止**、`flatten_on_halt` なら成行で手仕舞い、Webhook に通知
- paper では先物の清算も再現 (清算されたら残りを手仕舞って通知)
- 新しい確定足があれば、先物のファンディングを反映してから戦略を実行し、約定・資産推移を D1 に記録
  (`NOTIFY_FILLS=true` で約定も通知)。戦略が「現状維持」でも先物口座のレバレッジがずれたら配分し直す
- 毎日 00:05 UTC に全 bot の成績サマリを通知

エンドポイント (`ADMIN_TOKEN` 設定時は `Authorization: Bearer <token>` か `?token=` が必要):

| | |
|---|---|
| `GET /` | ダッシュボード (cron の状態・所要時間・起動の遅れ、合計資産、直近 1 時間のエラー、管理外の持ち高、bot ごとの状態・損益・DD・勝率・連敗・シャープ・30 日の資産推移、約定の質、直近のイベント) |
| `GET /bots/:id` | bot の詳細ページ (資産推移とピークからの下げのグラフ `?range=7d\|30d\|all`・持ち高・直近の約定・約定の質・イベント・リスク上限までの余裕) |
| `GET /api/bots` | 全 bot の成績 |
| `GET /api/bots/:id` | 詳細 (状態・直近約定・イベント) |
| `GET /api/events` | 停止・エラー等のイベント |
| `POST /api/bots/:id/halt?flatten=true` | 手動停止 (flatten で手仕舞い) |
| `POST /api/bots/:id/resume` | 再開 (ピーク・連敗数は現在値から数え直し) |
| `POST /api/tick` | cron を待たずに 1 回実行 |
| `GET /metrics` | Prometheus 形式のメトリクス (資産・DD・持ち高・停止・エラー・cron の遅れ) |
| `GET /healthz` | **認証なし**。cron が 3 分以上完了していなければ 503 (外部の死活監視・デプロイ後の確認用) |

ダッシュボードをブラウザで見るなら、トークンを URL に載せるより
Cloudflare Access で Worker のドメインを保護するのがおすすめです (`/healthz` と `/metrics` は Bypass に)。

長期の推移やアラートは、OSS の監視スタック (Prometheus + Grafana + Uptime Kuma, `deploy/monitoring/`) で見られます。
`HEARTBEAT_URL` を設定すると cron が完了するたびに ping するので、Healthchecks.io などで「止まった」ことを検知できます。
→ [docs/ops.md](docs/ops.md)

## チェーン間アビトラ (常時起動サーバー, シャドーモード)

Cloudflare の cron では間に合わない速度の戦略は、安い VPS で常時動かします。
まずは売買せずに機会を測る **シャドーモード** です (秘密鍵不要)。

```bash
python -m tbf.arb check     # 設定確認
python -m tbf.arb run       # 監視
python -m tbf.arb report    # 集計
```

設定は `arb.toml`、サーバー設置は `deploy/setup-server.sh`。詳細とセキュリティのチェックリストは [docs/arb.md](docs/arb.md)。

## DEX 間ファンディング差 (常時起動サーバー, シャドーモード)

perp DEX のファンディングレートを**年率に正規化**して会場間で比べ、手数料とスリッページを引いても
黒字になる差があるかを測ります。こちらも売買しません (秘密鍵・API キー不要)。

```bash
python -m tbf.funding check            # 会場につながるか・建てが設定と合っているか
python -m tbf.funding run              # 監視
python -m tbf.funding report --days 7  # 会場ペアのランキング
```

設定は `funding.toml` と会場レジストリ `data/venues.toml` の 2 つ。詳細は [docs/funding.md](docs/funding.md)。

## 開発

```bash
uv run pytest                       # テスト (コア / Worker 本体を sqlite で / entry.py をスタブで)
python scripts/build_worker.py      # .build/ を生成 (bot の読み込みチェックも兼ねる)
npm run build && npx wrangler dev --env paper --test-scheduled   # ローカル実行 (/__scheduled で cron 発火)
npx wrangler d1 migrations apply trade-bot-paper --env paper --local   # ローカル D1 の初期化
```

## 前提と制約

- 取引所: **Binance 現物** (paper・live の発注) と **Hyperliquid 無期限先物** (データ・paper)。
  **GMOコイン / bitbank の現物** はコストモデルと paper の執行だけ (本番発注は未実装)。本番の注文は成行のみで、
  指値はバックテストと paper でしか通りません。
  価格・足は現物が `api.exchange.coinbase.com`、無期限先物が `api.hyperliquid.xyz`
  (`COINBASE_URL` / `HYPERLIQUID_URL` で変更可)。**Binance は Cloudflare Workers から安定して取れない**ので
  データの取得元には使いません (実測と理由は `docs/market-data.md`)。
  取引所を足すときは `tbf/market/` にデータ取得、`tbf/worker/brokers.py` に発注を実装し、`LIVE_SUPPORTED` に登録します
- live でも bot ごとの口座は D1 上の仮想口座 (`capital` を割り当て、取引所ごとの現金と持ち高) として管理します。
  同じ取引所口座で複数 bot を動かせますが、口座の実残高とは照合しません
- 取引所間の資金移動は、paper では自動 (1 回 `transfer_fee_usd`) ですが、**本番では自動化しません**
  (出金権限のある鍵を置かないため)。必要になったら通知するので手動で移してください
- 先物口座から移せるのは「現金 + 含み損益 - 必要証拠金」まで (クロスマージンの引き出し可能額の近似) としています
- 同じ確定足での二重発注は D1 の `claim_candle` と Binance の `newClientOrderId` で防いでいます
- Python Workers は起動に CPU 時間を使うため、Workers の **Paid プラン** を推奨します
  (Free プランの CPU 上限 10ms/リクエストでは足りない可能性があります)
- cron は 1 分間隔なので、約定は足の確定から最大 1 分程度遅れます (バックテストは次足始値で約定)
