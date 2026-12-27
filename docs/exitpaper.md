# stETHの乗換とalUSDの売却見積（paper専用）

Ethereumの公開データだけを読む独立した2サービス。発注・署名・ウォレット接続・実口座の参照機能はない。[直接償還](redeempaper.md)の読み取り部品を使う。台帳は別々で、両方の数字や直接償還の損益を合算しない。

|サービス|台帳|ループバックの監視ポート|
|---|---|---|
|rotation-paper|/var/lib/trade-bot-rotation-paper/rotation.sqlite|8797|
|alusd-paper|/var/lib/trade-bot-alusd-paper/alusd.sqlite|8798|

## ① rotation

8 stETHをCurveでETHに交換し、同量のWETHでmETHを全量購入する見積を約24秒ごとに取得する。償還予定ETHに対する割引率（1 − 8 ÷ 償還予定ETH）が2%以上なら合図を記録し、4ブロック後に同じ条件を満たせば仮想購入する。途中のブロックは判定に使わない。確認が遅れた場合は新たな合図からやり直す。停止、参照先変更、古いオラクル、最低数量未達は新規購入を見送る。

仮想購入から7,200ブロック以降、累計配分が入口時点の累計申請と今回の償還額の合計に届き、確定遅延も満たしたところで、償還ETHをstETHへ戻す見積を取る。条件を満たすまで資金を拘束する。保有し続けた場合のリベース込みの枚数、入口80万・出口30万gas（各基本料＋1 gwei、1 ETH≒1 stETH）、元本の0.5%を差し引く。CLOSEだけを集計し、割引が一度2%を下回るまで再購入しない。償還の順番と全量約定は推定で、同じ割引を使う直接償還と同時には運用できない。

## ② alusd

[第三者の売却例](https://etherscan.io/tx/0x08c5333dae3b8e1e2fa78bbecda72b75ce0e473a5dabefabdfd998536c5225a7)の残額8,380.632909523274885149 alUSDを仮に保有しているとする。同一ブロックで4経路（USDC直接、DOLA経由、持分からUSDC、USDT経由）と2経路（直接と3pool経由を半分ずつ）を比較する。DOLAは現tickの中だけを計算する。各脚の支払側残高が足りない場合、見積が欠けた場合、ブロックの照合に失敗した場合は採用しない。一括約定や金庫の引出し可否は保証できない。

約15分ごとのQUOTEは参考値。日次のDAILYは15時30分UTC（翌日0時30分JST）以降の最初のブロック、RECHECKはその次のブロックで再評価する。観測窓は2分で、停止中の過去日にはさかのぼらない。confirmed4とconfirmed2は各経路が両時点で原価と元本の0.5%を超えたかを示す。元本13,518.622164 USDC、予備費5ドルを含む分岐7,947.799457 USDCから旧売却ガス1.769017ドルを引き、2026年12月24日15時31分23秒UTCから年5%の追加資金費と各経路のガスを加える。4本1,216,787、2本550,000 gas、基本料と優先料中央値、ETHは2,000ドル固定。advantageはガス控除後の差で、台帳の金額単位はマイクロUSDC。新規購入や売却約定は記録せず、日をまたいだ差額も合計しない。

## 起動と確認

ローカルではリポジトリ直下で実行する。連続観測には once の代わりに run を使う。同じ台帳への二重起動を拒否する。再起動時は直近の状態を読み込み、通常の観測履歴とエラーは約30日保存する。

```sh
python3 -m tbf.exitpaper rotation once
python3 -m tbf.exitpaper alusd once
python3 -m tbf.exitpaper rotation report
python3 -m tbf.exitpaper alusd report
```

VPSは[既存の自動更新](vps.md)が有効ならmain反映時に deploy/services の2つのunitを取り込む。鍵やenvの追加は不要。監視はPrometheusの up と exitpaper_last_success_seconds の両方を見る。値が0のまま、または更新が止まった場合はjournalと exitpaper_last_failure_seconds を確認する。台帳の時刻はUTC。

```sh
systemctl is-active rotation-paper alusd-paper
journalctl -u rotation-paper -u alusd-paper -n 20 --no-pager
curl -fsS http://127.0.0.1:8797/metrics
curl -fsS http://127.0.0.1:8798/metrics
cd /opt/trade-bot-factory
sudo -u tradebot python3 -m tbf.exitpaper rotation report --dir /var/lib/trade-bot-rotation-paper
sudo -u tradebot python3 -m tbf.exitpaper alusd report --dir /var/lib/trade-bot-alusd-paper
```
