# trade-bot-factory

`bots/` に Python で売買 bot を書いて main に入れると、VPS (AWS など) の常時起動サーバーで動く (paper / live)。
構成と使い方は `README.md`、サーバーの設置と更新は `docs/vps.md`、運用と監視は `docs/ops.md`、価格の取得元は `docs/market-data.md`。
入口は `tbf/server/`、本体は `tbf/worker/`。以前は Cloudflare Workers でも動かしていたが、やめた。

## 話し方

シンプルに話す。結論を先に、短く。専門用語を並べず、普通の言葉で。日本語で。

## 守ること

- **main へのマージ = サーバーの更新 (paper → live)。** VPS で自動更新を有効にしていれば、main が進むと
  5 分以内にサーバーが取りに来る (`docs/vps.md`)。main に直接 push しない。PR を作るのは頼まれたときだけ。
  更新が動かないのは、文書・`.claude/`・`.github/`・`docs/` だけの変更のとき (`deploy/auto-update.sh`)。
  `deploy/services/*.service` (gap-paradex など常駐の道具) も、main に入ればサーバーで自動で起動し Grafana に出る (`docs/vps.md`)。
- **本番の操作は人間がやる。** VPS での `deploy/setup-bot-server.sh`、サーバー上の設定・DB の書き換え、
  bot の停止・再開 (`/api/bots/<id>/halt`・`/resume`) は実行しない。
  必要だと思ったら、理由とコマンドを添えて伝える。
- **`deploy` に `"live"` を足すのは、人間が明示的に指示したときだけ。** 新しい bot は `["paper"]` まで。
- **歯止めの固定値は変えない。** コードに「採用基準の固定値。変更には人間の承認が必要」とある値
  (`*_carry_breaker` の閾値など) は、変えない・`params` に移さない・スイープしない。
- **依存は必要なものだけ、`pyproject.toml` 経由で。** 標準ライブラリで足りるなら足さない。足すときは
  `pyproject.toml` に足す → `uv lock` → `uv export --frozen --no-dev --no-header --format requirements-txt -o requirements.txt`。
  サーバーは `requirements.txt` (版とハッシュを固定) から入れる (`docs/vps.md`)。bot が import してよいのは、標準ライブラリ・`tbf`・`pyproject.toml` にある依存だけ。
- **migration は追加だけ。** 列を消す・名前を変えるときの手順は `docs/ops.md`。
- **bot の削除・`deploy` から外す・instruments の別名の変更は、先に持ち高の手仕舞いが要る。**
  勝手にやらず、必要だと伝える。
- 鍵やトークンをコード・ログ・コミットに書かない。

## 確認

```bash
uv sync
uv run pytest
uv run python scripts/check_bots.py       # bot の読み込み・価格の取得元・live 対応のチェック
python -m tbf.backtest --bot <id> --days 180
```

バックテストと一部のテストは公開マーケットデータ API に出ていく。ネットワークが閉じた環境で落ちたら、
変更のせいか届かないだけかを切り分ける。「手元では通るのに本番だけで落ちる」が何度も起きているので
(`docs/market-data.md`)、手元で確かめたことと、サーバーでしか確かめられず未確認のことを分けて伝える。

## 仕事の振り分け (`.claude/agents/`)

小さな作業は自分でやる。まとまった作業や、独立した目が要るときに任せる。

| エージェント | 任せること |
|---|---|
| `strategist` | `bots/` に戦略を書く・変える、バックテストで一次評価 |
| `validator` | 候補を独立に疑って検証する。paper に出す前と live に上げる前は必ず通す |
| `platform-engineer` | `tbf/`・`worker/`・`migrations/`・`scripts/`・CI の実装と修正 |
| `ops-investigator` | 動いている Worker の不調を読み取りだけで切り分ける |

bot を書いた本人 (自分や `strategist`) の報告だけで採否を決めない。採否の判断は人間がする。

## リポジトリに無いもの

コード中の「採用基準 §…」「ゲートA」「TRA-xx」が指す文書は、以前の作業環境にありここには無い。
中身を推測で補わない。必要なら人間に聞く。
