# 監視タグ後の初回ポンプを買うペーパーBot

Linux のリポジトリ直下で `.venv/bin/python -m tbf.monpump --capital 1000`。一回だけなら `--once`。終了は Ctrl+C。同じ状態ファイルで再開すると残高、使用済みタグ、保有数量、最高値を引き継ぐ。初期資金は新規作成時のみ有効。別口座は `--state data/monpump/second.json`。標準の状態ファイルは `data/monpump/paper.json`。同時起動はファイルロックで防ぐ。Worker の自動登録対象外。公開データのみで実注文機能はない。

- Binance 英語告知の Monitoring Tag to Include から30日間監視。告知後に始まる UTC 現物1時間足の終値が始値比+15%以上、USDT売買代金が直前168本の中央値の10倍以上。最初の一致のみ有効。確定から60秒を過ぎたら見送る。取引可能な同名のUSDT無期限が必要。
- 評価額の10%を証拠金とし、2倍の想定元本でロング。残高不足時は見送り。建値の85%と最高値の70%の高い方で売却。期限なし。建てた分の途中からは観測値、その後は確定した1分足で高値を更新。足内は始値→安値→高値→終値を仮定。既存の逆指値はポーリング中も監視。認識した廃止告知で決済。告知は通常30〜60秒間隔、保有時の価格は約5秒間隔。通信遅延、停止、告知書式の変更による見落としがあり得る。
- 片道0.35%の費用、損切り・追従決済でさらに2%の滑りを仮定。資金調達は公開履歴を取得できた分を反映。強制清算、数量丸め、板の厚みは再現しない。
- history に売買記録、positions に保有明細、metrics に評価額、損益（USDT）、現在と最大のドローダウン（負の小数）を保存。DDは稼働中の観測ベースで停止中の最大変動を含まない。

## paper の状態確認

```bash
.venv/bin/python -m tbf.monpump --status
```

保存済み口座を読み取る。ネットワーク通信とファイル更新は行わず、常駐中も利用可能。
`waiting` は初回シグナル待ちの現物ペア。対応する先物の取引可否はシグナル発生時に確認する。
`poll_age_seconds` は最後の記録からの経過秒数で、正常時は約1分ごとに更新する。
180秒を超えるか記録がなければ `stale` が true になる。プロセスの死活は systemctl で別途確認する。
`errors` に取得失敗がある場合はログを確認する。`--once` は一巡中に失敗があれば終了コード1を返す。

## VPS の独立サービス

`deploy/services/monpump-paper.service` に置いてあるので、VPS の自動更新が有効なら main へのマージで自動的に入って起動する
(`deploy/setup-bot-server.sh` の「常駐の道具」)。手で入れ直すときは `sudo bash deploy/setup-bot-server.sh`。
trade-bot@paper とは別プロセス・別口座で、live の設定は使わない。APIキーや環境ファイルは不要。
新規口座は1,000 USDT。ローカルの状態ファイルは自動移行しない。

```bash
sudo systemctl status monpump-paper.service
sudo journalctl -u monpump-paper.service -n 30
sudo -u tradebot /usr/bin/python3 -m tbf.monpump --status --state /var/lib/trade-bot-monpump-paper/paper.json
```

Grafana では「trade-bot-factory 検証 (見るだけの道具)」のページの一番下に monpump の欄がある
(評価額・損益・ドローダウン・監視中の銘柄と期限・保有中・最近の決済・ログ)。数字は `127.0.0.1:8792/metrics`
(`--metrics-port`、`MONPUMP_METRICS_PORT`) に出し、保存済みの状態ファイルから作る。
10 分記録が進まないと `MonpumpStale`、プロセスごと止まると `ServiceDown` の警告が出る。

このサーバーでだけ止めるときは `sudo SERVICES_OFF="monpump-paper" bash deploy/setup-bot-server.sh`
(ほかに止めているものがあれば並べる)。どのサーバーでも止めるなら unit を main から消す。保存済みの仮想ポジションは残る。
