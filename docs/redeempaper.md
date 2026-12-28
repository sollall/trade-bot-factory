# redeempaper 直接償還のペーパー取引

Ethereum の mETH・tBTC・stETH・weETH、Arbitrum の Stata を公開データで観測し、割安な持分を買って償還した場合の損益を台帳に記録する。発注・署名・鍵の読み込み機能はない。標準ライブラリと既存の tbf だけを使う。

VPS の [redeem-paper](../deploy/services/redeem-paper.service) は `/var/lib/trade-bot-redeem-paper/paper.sqlite` に保存する。`http://127.0.0.1:8803/metrics` で経路ごとの最終標本時刻、保有、合図数、決済数、決済損益を確認できる。ETH と BTC は別集計。[rotation](exitpaper.md) と mETH 直接償還の同じ機会を二重に利益計上しない。

## 使い方

リポジトリのルートで Linux または macOS の Python 3.12 以上を使用する。

~~~sh
python3 -m tbf.redeempaper replay         # 過去の急落をオフラインで再生
python3 -m tbf.redeempaper once           # 現在の5経路を1回観測して保存
python3 -m tbf.redeempaper run            # Ctrl+C で終了。次回は同じ台帳から再開
python3 -m tbf.redeempaper report         # 別の端末からも集計できる
~~~

- 台帳は `data/redeempaper.sqlite`。試すときは `run --cycles 3 --db data/redeempaper-check.sqlite` で3回だけ観測できる。別台帳の集計にも同じ `--db` を指定する。1台帳で同時に起動できる観測プロセスは1つ。
- 原則24秒ごとに観測する。Stata は合図後に最短2秒で再照会。実際の遅延は通信時間とブロック更新に左右される。止めていた間の売買は作らない。再開後に初めて償還条件を観測した時刻まで資金費用を計上する。
- `once` は合図や保有も更新する。通信失敗時は終了コード1、`run` は次回も観測する。チェーン全体の照会失敗ならそのチェーンの合図を取り消し、保有は維持する。60秒超前のブロック、10秒超未来のブロック、チェーンIDの相違を拒否する。
- 台帳の `ticks` はブロック・時刻・判定・理由・決済損益・入力データ、`states` は再開用、`faults` は通信失敗。通常の見送り・待機と障害履歴は約7日間、合図・取消・売買と各経路の最新行は残す。時刻は UTC、損益の内部単位は ETH・BTC とも 10の−18乗。画面の損益は原資建て。各経路に別の元手を仮定し、同時に同じ資金を使えるとはみなさない。

## 判定

[初期設定](../tbf/redeempaper/engine.py)は試験用。全量購入の見積もりから契約上の控除後の償還額を求める。割引率は 1 − 元本 ÷ 償還額。費用後の損益率は（償還額 − 元本 − ガス − 追加費用 − 資金費用）÷ 元本。

| 対象 | 仮想元本 | 割引の下限 | 追加費用 | 費用後の下限 | 再確認まで | 入口で仮定した拘束 |
|---|---:|---:|---:|---:|---:|---:|
| mETH | 8 WETH | 2% | 0.5% | 0.5% | 48秒 | 1日 |
| tBTC | 1.25 WBTC | 2% | 0.5% | 0.5% | 48秒 | 1日 |
| Stata | 1 WETH | 0.2% | 0.1% | 0.05% | 2秒 | 即時 |
| stETH | 8 ETH | 2% | 0.5% | 0.5% | 48秒 | 7日 |
| weETH | 5 WETH | 元本比1% | 0.5% | 0% | 4ブロックかつ48秒以上 | 10日 |

- `SIGNAL` は条件成立。次の観測でも条件が続き、再確認時間を過ぎれば仮想購入する。経過中に条件を外れたら `CANCEL`。合図から120秒超、Stata は10秒超で新しい合図からやり直す。
- `OPEN` は仮想購入と償還申請を同じブロックで行う想定。`WAIT` は償還待ち、`REVIEW` は長期拘束等、`CLOSE` は下記の代理条件での仮想決済。`ATOMIC` は Stata の即時償還試算。決済までは同じ経路に追加投入しない。決済後は割引不足を一度観測するまで再購入しない。
- `SKIP` は見送り。`IGNORE` は同じか古いブロック。費用後見込がプラスでも原資が未確認のままなら決済損益に含めない。未決済の損失は集計に現れないので拘束中の元本も併せて確認する。
- 資金費用は拘束期間に年4%の単利。ガスは入口の基本料＋1 gwei で mETH・stETH は70万、tBTC は60万。BTC換算は更新から2時間以内の Chainlink ETH/USD と BTC/USD。Arbitrum は基本料＋0.01 gwei で90万、さらに L1 分を 0.0001 ETH と仮定。追加費用には補充や値ずれの予算を置いた。待機中の在庫費用、税、失敗ガス、実際の再調達価格、競合による不成立は未反映。

## 償還をどう推定するか

1. **mETH**　Uniswap V3 の全量見積もりを [Staking](https://github.com/mantle-lsp/contracts/blob/main/src/Staking.sol) で ETH に換算。[申請キュー](https://github.com/mantle-lsp/contracts/blob/main/src/UnstakeRequestsManager.sol)の累積申請額の末尾に仮の受取額を足し、その額への配分とオラクルのブロック確定が両方揃うまで待つ。仮の申請がその後の実際の配分に影響しないと仮定する。
2. **tBTC**　Curve の WBTC → tBTC から [Threshold](https://github.com/threshold-network/tbtc-v2/blob/main/solidity/contracts/bridge/Redemption.sol) の最低量・手数料・最大送金費を反映。割安時に限り [Blockstream](https://github.com/Blockstream/esplora/blob/master/API.md) でアクティブウォレットの P2WPKH の確認済み UTXO を照合し、未払額を除いた残高を確認する。申請後、同じウォレットの RedemptionsCompleted を6ブロック後まで待って判定する。これは第三者の支払いで、仮の申請の着金・同じバッチへの採用・WBTC の補充を証明しない。タイムアウト後は未決済のまま要確認。
3. **Stata**　Arbitrum の Uniswap V3 で WETH → rETH、[Balancer V3](https://github.com/balancer/balancer-v3-monorepo/blob/main/pkg/interfaces/contracts/vault/IRouter.sol) で rETH → waArbWETH、Aave で WETH に戻す。[Vault とプールの停止](https://github.com/balancer/balancer-v3-monorepo/blob/main/pkg/interfaces/contracts/vault/IVaultExtension.sol)・復旧モード・Aave の状態を確認する。実残高、仮想残高、購入元 Vault の maxRedeem のいずれかが足りなければ見送る。maxRedeem は保有者依存のため購入後の自分の上限の代用。複数の見積もりを同じブロックで組み合わせた試算で、一括実行の成功は未確認。
4. **stETH**　Curve の ETH → stETH を [Lido の出金待ち](https://docs.lido.fi/contracts/withdrawal-queue-erc721/)の末尾に加える想定。申請時の最終番号を確定済み番号が越えたら、取得量とその時点の持分換算額の小さい方で仮想決済。実際の割当額と確定時の減額は再現しきれない。

5. **weETH**　Uniswap V3 の手数料 0.01% のプールで 5 WETH 全量を見積もる。購入枚数 × getRate が 5.05 ETH 以上で、110万 gas（基本料＋1 gwei）と追加費用・資金費用を引いても元本割れしない場合に合図を出す。過去の約6時間間隔の研究より短い通常24秒間隔で観測し、合図後は最短5秒で確認する。4ブロック後を逃せば再度合図から始める。購入・unwrap・通常出金申請を一括で仮定する。購入時の次の[出金券番号](https://github.com/etherfi-protocol/smart-contracts/blob/master/src/withdrawals/WithdrawRequestNFT.sol)を代理に使い、その券が有効かつ確定済みなら、確定時の換算額と当初の予定額の小さい方で決済する。第三者が先に請求して有効性を確認できない場合などは未決済のまま残る。自分の申請の成功・実際の支払いは検証できない。既存の replay 標本に weETH は含まれない。

## 検算

事前に選んだ急落時の[公開標本](../tbf/redeempaper/samples.json)を同じ判定処理で再生する。独立した期間外成績や年利を表す標本ではない。再採取する場合は `python3 -m tbf.redeempaper.history` で過去ブロックの読取結果を標準出力に出せる。過去の BTC 原資に現在の UTXO は使わない。

| 再生した局面 | 結果 |
|---|---|
| mETH 2025/2/21、2026/11/27 | 8 ETHずつ。12.06時間後 +0.50304935 ETH、24.05時間後 +0.24939763 ETH |
| tBTC 2026/11/20、12/4 | 当時の BTC 原資未照合で見送り |
| Stata 2026/4/19 | 枠不足の後に合図、次ブロックで値差消滅。取消 |
| stETH 2026/12/4 | ガスなどを含めると赤字で見送り |

~~~sh
python3 -m tbf.redeempaper replay
.venv/bin/python -m pytest -q tests/test_redeempaper.py tests/test_lstdip.py
~~~
