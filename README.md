# trade-bot-factory

`bots/` に **Python** で bot を書いて main に入れると、常時起動のサーバー (VPS) で動き出す売買 bot の工場です。

- **paper** (ペーパートレード) と **live** (本番) を、同じコードの別サービスとして動かす
- 毎分動いて、確定足ごとに戦略を実行し、**成績を監視**して閾値を超えたら自動停止 + 通知
- **ローカルでバックテスト** — 本番と同じ Python の戦略コード・売買ロジックで検証

```
            ┌──────────── bots/<id>/bot.py ──────────────────┐
            │  bot = Bot(instruments={...}, timeframe=...,    │
            │            strategy=..., deploy=["paper"])      │
            └──────┬──────────────────┬──────────────────────┘
                   │                  │  main にマージ → サーバーが取りに来る
  python -m tbf.backtest         ┌────┴──────────────┐
   (ローカル・過去データ)          ▼                    ▼
                         trade-bot@paper        trade-bot@live
                         PaperBroker (疑似約定)   取引所ごとの実注文
                         sqlite: 口座/約定/資産    sqlite: 口座/約定/資産
                         └── 監視: DD・日次損失・連敗 → 停止 + Webhook 通知
                         └── ダッシュボード / API / 日次レポート
```

## VPS (AWS など) で動かす

外に出る IP を固定できるので、取引所の鍵を IP で制限できます。詳しい手順と注意は [docs/vps.md](docs/vps.md)。

**動かす** (サーバーに SSH で入って):

```bash
git clone https://github.com/sollall/trade-bot-factory.git /tmp/tbf
sudo bash /tmp/tbf/deploy/setup-bot-server.sh            # 設置して起動 (paper)。更新もこれ
sudo nano /etc/trade-bot/paper.env                         # ADMIN_TOKEN, WEBHOOK_URL など
sudo systemctl restart trade-bot@paper
sudo AUTO_UPDATE=on bash /opt/trade-bot-factory/deploy/setup-bot-server.sh   # 任意: main が進むたびに自動で更新 (5 分おき)
```

Grafana も置くなら [docs/vps.md](docs/vps.md) の「Grafana で見る」(最初の起動だけ手で行う。そのあとは、bot も常駐の道具 (gap-paradex など) も、
main に入れば自動で起動して Grafana に出る)。

**出先から Grafana を見る (Tailscale)** — 自分の端末同士だけがつながる網を作る。AWS のファイアウォールは SSH のみのままでよい:

```bash
# 先に、見るのに使うスマホ・PC に Tailscale のアプリを入れてログインしておく (https://tailscale.com/)
curl -fsSL https://tailscale.com/install.sh | sh   # サーバーに入れる
sudo tailscale up                                  # 表示された URL を開いて、同じアカウントでログイン
sudo tailscale serve --bg --https=8443 3000        # Grafana を網の中にだけ出す (443 番は通知の受け口用に空けておく)
sudo tailscale serve status                        # 出ている URL (https://<サーバー名>.<網の名前>.ts.net:8443) を端末のブラウザで開く
```

- **`tailscale funnel` を手で使わない。** こちらはインターネット全体に公開してしまいます (例外は通知の受け口だけ。`docs/vps.md`)。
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
| 本体 | `tbf/worker/` | 毎分の処理・DB への記録・ブローカー (paper/live)・通知・ダッシュボード・API |
| 入口 | `tbf/server/` | sqlite / 毎分のループ / 小さな HTTP サーバーで `tbf.worker` を動かす (`docs/vps.md`) |
| チェック | `scripts/check_bots.py` | bot の読み込み・価格の取得元・live 対応を、動かす前に確かめる (CI) |

フレームワークは今のところ **標準ライブラリだけ** で書かれていて、サーバーでもローカルでも同じコードが動きます (依存の足し方は [docs/vps.md](docs/vps.md) の「依存を足す」)。
戦略関数は「銘柄ごとの目標の持ち高 (資産に対する比率, マイナスはショート)」を返すだけです。
差分の発注、取引所間の資金配分、手数料・スリッページ、ファンディング、証拠金と清算はフレームワーク側が行うので、
1 銘柄のトレンドフォローからデルタニュートラル・ペアトレードまで、同じ形でバックテスト → paper → live に進めます。

## bot の追加

```bash
python scripts/new_bot.py my_bot        # bots/_template からコピー (--fast を付けると高頻度 bot。下)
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
(例: ETH 現物ロング + 先物ショートでファンディングを受け取る):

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
| いまの値段 | `price` (主銘柄) `prices` (別名 -> 値段)。実行時点の値段 (バックテストでは確定足の終値) |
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
(本番で板に指値を置く仕組みは未実装で、live では気配を受け取るとエラーにします)。

**価格データの取得元**: `price_source=("coinbase", "BTC-USD")` を渡すと、売買の会場と別のところから
足・価格を取ります。**現物レッグはすべてこの形で Coinbase の USD 建てを使います**
(近似の誤差幅は `tbf/core/instrument.py` のコメント)。理由は 2 つで、国内業者 (`gmo` / `bitbank`) の板は
JPY 建てで `tbf/market/` に取り込みがないこと、Binance は地域・IP の制限で届かないことがあるので
価格の取得元にしない決まりにしていること (`docs/market-data.md`)。取得元を足すときは `tbf/market/` に実装して `MARKET_VENUES` に登録します。

**本番 (live) で発注できるのは今は Binance 現物だけ** です。Hyperliquid の先物は paper まで動きます
(`x2_multicoin` もここで止まっています。足りないものは `docs/ops.md` の「x2_multicoin を本番に出すには」)。
未対応の銘柄を含む bot を `deploy=["live"]` にすると、CI のチェックとサーバーの起動前チェックで止まります。

> bot で使えるのは、標準ライブラリ・`tbf`・`pyproject.toml` にある依存だけです (今は依存なし。足し方は [docs/vps.md](docs/vps.md) の「依存を足す」)。

**高頻度 bot**: `Bot(..., interval=5)` のように秒数を付けると、確定足ごとではなく 5 秒ごとに戦略が呼ばれます
(`python scripts/new_bot.py my_bot --fast` でひな形)。いまの値段は `ctx.price` / `ctx.prices["別名"]`、足は今まで通り `ctx.candles`。
1 秒未満は不可、気配は未対応、
バックテストは足ごとの近似です。詳しくは [docs/vps.md](docs/vps.md) の「高頻度 bot」。

### 推奨フロー

1. `python -m tbf.backtest --bot my_bot` で検証
2. `deploy=["paper"]` で PR を作ってマージ → サーバーの paper で実データ検証
3. 良ければ `deploy=["paper", "live"]` にする PR をマージ → 本番稼働

詳しくは [docs/ops.md](docs/ops.md)。

## ローカルバックテスト

```bash
uv sync                                                     # 初回のみ (テスト用の pytest を入れる。本体は依存なし)
python -m tbf.backtest --bot btc_vol_breakout --from 2025-01-01 --to 2025-07-01
python -m tbf.backtest --bot btc_vol_breakout,btc_trend_funding_throttle --days 180   # 同じ期間で並べて比較
python -m tbf.backtest --bot btc_vol_breakout --param entry_n=55 --param exit_n=20        # パラメータ上書き
python -m tbf.backtest --bot btc_vol_breakout --sweep entry_n=20,40,55 --sweep exit_n=10,20   # 総当たり
python -m tbf.backtest --bot btc_vol_breakout --csv ./data.csv                        # 手持ちデータ (1 銘柄 bot のみ)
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
python -m tbf.backtest --bot btc_vol_breakout --days 1000 \
    --sweep entry_n=20,40,55 --sweep exit_n=10,20 \
    --walk-forward 365:90 --objective sharpe
```

1. 期間を「学習 365 日 + 検証 90 日」の窓に分け、90 日ずつずらす
2. 各窓で、学習期間に全組み合わせを試して `--objective` (`sharpe` / `return` / `calmar`) が最も良い設定を選ぶ
3. 選んだ設定で続く検証期間を走らせ、検証期間の成績を資金を引き継いでつなぐ (OOS)

出力の読み方:

- **検証期間をつないだ成績 (OOS)**: 実際に運用していたら得られたはずの成績に近いもの
- **同じ期間・後から見た最良**: 全期間の結果を見てから選んだ設定を、同じ期間で走らせた成績
- **効率** (OOS の年率 / 後から見た最良の年率): 1 に近いほど過去への合わせすぎが小さい。大きく下回るなら、総当たりで見えていた成績は当てにならない
- **選ばれた回数**: 窓ごとに毎回違う設定が選ばれるなら、パラメータが安定していない

結果は `reports/<id>.walkforward.json` / `.html`。各検証期間はノーポジションから始めるため、
窓の切り替わりで建て直しのコストがかかり、OOS はやや保守的 (悪め) に出ます。
OOS は、各検証期間の収益率 (その期間の開始資産に対する倍率) を元の bot の資金に掛けてつないだものです。
元本を変えたときの成績を見たいときは、`--param capital=2000` のように bot の資金そのものを変えて走らせてください。
Hyperliquid の 1 時間足は直近約 208 日までなので、窓の数を確保するには学習・検証期間を短めにしてください。

## 監視

サーバーは毎分すべての bot について:

- 現在価格で資産を評価し、ピーク・日初資産を更新
- `risk` の上限 (最大ドローダウン / 日次損失 / 連敗数) を超えたら **停止**、`flatten_on_halt` なら成行で手仕舞い、Webhook に通知
  - `halt_in_paper=False` にすると paper では止めない (live だけ止める)
  - `daily_loss_resume_hours=24` のように書くと、日次損失の停止だけ、その時間が経ったら自動で再開する。ドローダウン・連敗・手動の停止と、持ち高が残った停止は人間が再開する。`daily_loss_max_resumes=3` で自動の再開を 3 回までにできる (使い切ったら人間が再開するまで止まったまま。回数は人間が再開すると 0 に戻る)。自動の再開は日初だけ数え直し、ピークはそのまま (ドローダウンの上限は効き続ける)
- paper では先物の清算も再現 (清算されたら残りを手仕舞って通知)
- 新しい確定足があれば、先物のファンディングを反映してから戦略を実行し、約定・資産推移を DB に記録
  (`NOTIFY_FILLS=true` で約定も通知)。戦略が「現状維持」でも先物口座のレバレッジがずれたら配分し直す
- 毎日 00:05 UTC に全 bot の成績サマリを通知

エンドポイント (`ADMIN_TOKEN` 設定時は `Authorization: Bearer <token>` か `?token=` が必要):

| | |
|---|---|
| `GET /` | ダッシュボード (tick の状態・所要時間・起動の遅れ、合計資産、直近 1 時間のエラー、管理外の持ち高、bot ごとの状態・損益・DD・勝率・連敗・シャープ・30 日の資産推移、約定の質、直近のイベント) |
| `GET /bots/:id` | bot の詳細ページ (資産推移とピークからの下げのグラフ `?range=7d\|30d\|all`・持ち高・直近の約定・約定の質・イベント・リスク上限までの余裕) |
| `GET /api/bots` | 全 bot の成績 |
| `GET /api/bots/:id` | 詳細 (状態・直近約定・イベント) |
| `GET /api/events` | 停止・エラー等のイベント |
| `POST /api/bots/:id/halt?flatten=true` | 手動停止 (flatten で手仕舞い) |
| `POST /api/bots/:id/resume` | 再開 (ピーク・連敗数は現在値から数え直し) |
| `POST /api/tick` | 次の分を待たずに 1 回実行 |
| `POST /api/signals/:id` | 外のアラート (TradingView など) から bot へ通知を渡す (`SIGNAL_TOKEN` でも通る。`docs/vps.md`) |
| `GET /api/bots/:id/signals` | 届いた通知の記録 (直近 100 件) |
| `GET /metrics` | Prometheus 形式のメトリクス (資産・DD・持ち高・停止・エラー・tick の遅れ) |
| `GET /healthz` | **認証なし**。tick が 3 分以上完了していなければ 503 (更新後の確認用) |

サーバーは `127.0.0.1` でしか待ち受けないので、見るのは SSH トンネルか Tailscale 越しです ([docs/vps.md](docs/vps.md))。

長期の推移は Prometheus + Grafana (`deploy/monitoring/`) で見られます。
`HEARTBEAT_URL` を設定すると tick が完了するたびに ping するので、Healthchecks.io などで「止まった」ことを検知できます。
→ [docs/ops.md](docs/ops.md)

## チェーン間アビトラ (シャドーモード)

毎分の tick では間に合わない速度の戦略は、別のプロセスで常時動かします。
まずは売買せずに機会を測る **シャドーモード** です (秘密鍵不要)。

```bash
python -m tbf.arb check     # 設定確認
python -m tbf.arb run       # 監視
python -m tbf.arb report    # 集計
```

設定は `arb.toml`、サーバー設置は `deploy/setup-server.sh`。詳細とセキュリティのチェックリストは [docs/arb.md](docs/arb.md)。

## Paradex の離した指値 + Hyperliquid のヘッジ (ペーパー)

Paradex の無期限先物に Hyperliquid の値段から 5% 離した指値を置き、刺さったら Hyperliquid でヘッジして Paradex の指値で閉じます。
いまは paper だけ (公開データで仮想売買。鍵不要)。live に切り替えられる形 (注文の出し先を差し替える) にしてありますが、live の注文はまだ作っていません。

```bash
uv run python -m tbf.pdxgap check     # 公開 API と WebSocket が読めるか (30 秒)
uv run python -m tbf.pdxgap run       # 動かす (状態は data/pdxgap/。再起動しても続く)
uv run python -m tbf.pdxgap report    # 集計
```

設定は `gap-paradex.toml`、サーバーでの常駐は `deploy/services/gap-paradex.service` (main に入れば起動し、Grafana の「価格差 bot (paper)」と「Paradex 詳細」に出る)。
手元でも上の `uv run` で同じものが動きます。詳細と live に残っていることは [docs/pdxgap.md](docs/pdxgap.md)。
同じ仕組みを Reya・Nado・edgeX・Extended で 1 つずつ動かす bot は [docs/dexgap.md](docs/dexgap.md)。

## dYdX の BTC オラクル更新と清算 (ペーパー)

外部市場で BTC が急変して戻ったときに、dYdX の仮指値と Binance の仮想ヘッジを検証します。
公開データだけを使い、注文は送信しません。手動で起動します。

```bash
uv run python -m tbf.dydxpaper run --seconds 300
uv run python -m tbf.dydxpaper report
```

約定の条件や記録の再生方法は [docs/dydxpaper.md](docs/dydxpaper.md) を参照してください。

## ラップトークンの割安の見張り (ペーパー)

ETH・BTC 系ラップトークンが DEX で一時的に安くなったのを買い、戻りで売ったとしたらどうなったかを、記録だけします (発注なし・鍵なし)。

```bash
uv run python -m tbf.lstdip once      # いまの割引を表示
uv run python -m tbf.lstdip run       # 見張り続ける
uv run python -m tbf.lstdip report    # 集計
```

設定は `lstdip.toml`、サーバーでの常駐は チェーンごとに `deploy/services/lstdip-*.service` の 3 つ (main に入れば起動する)。詳細は [docs/lstdip.md](docs/lstdip.md)。

## 開発

```bash
uv run pytest                       # テスト
python scripts/check_bots.py        # bot の読み込み・価格の取得元・live 対応のチェック
python -m tbf.server run --mode paper --db data/bot.sqlite   # ローカル実行 (http://127.0.0.1:8787/。Ctrl+C で止まる)
```

## 前提と制約

- 取引所: **Binance 現物** (paper・live の発注) と **Hyperliquid 無期限先物** (データ・paper)。
  **GMOコイン / bitbank の現物** はコストモデルと paper の執行だけ (本番発注は未実装)。本番の注文は成行のみで、
  指値はバックテストと paper でしか通りません。
  価格・足は現物が `api.exchange.coinbase.com`、無期限先物が `api.hyperliquid.xyz`
  (`COINBASE_URL` / `HYPERLIQUID_URL` で変更可)。**Binance はデータの取得元には使いません**
  (地域・IP の制限で届かないことがあるため。経緯は `docs/market-data.md`)。
  取引所を足すときは `tbf/market/` にデータ取得、`tbf/worker/brokers.py` に発注を実装し、`LIVE_SUPPORTED` に登録します
- live でも bot ごとの口座は DB 上の仮想口座 (`capital` を割り当て、取引所ごとの現金と持ち高) として管理します。
  同じ取引所口座で複数 bot を動かせますが、口座の実残高とは照合しません
- 取引所間の資金移動は、paper では自動 (1 回 `transfer_fee_usd`) ですが、**本番では自動化しません**
  (出金権限のある鍵を置かないため)。必要になったら通知するので手動で移してください
- 先物口座から移せるのは「現金 + 含み損益 - 必要証拠金」まで (クロスマージンの引き出し可能額の近似) としています
- 同じ確定足での二重発注は DB の `claim_candle` と Binance の `newClientOrderId` で防いでいます
- tick は 1 分間隔なので、約定は足の確定から最大 1 分程度遅れます (バックテストは次足始値で約定)
