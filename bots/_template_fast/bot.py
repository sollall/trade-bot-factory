from tbf import Bot, Context, Decision, Risk, perp, spot
from tbf.core import indicators as ind


def strategy(ctx: Context):
    # 高頻度 bot: 確定足ごとではなく、interval 秒ごとに呼ばれる。
    #   - 動き方と制限は docs/vps.md の「高頻度 bot」
    #   - 軽く書く。通信しない (前の回が終わるまで次の回は始まらない。長引いた回は飛ぶ)
    #   - バックテストは足ごとの近似 (timeframe の足 1 本に 1 回だけ呼ばれ、足の中の動きは見ない)
    #   - 気配 (Decision.quotes) は paper だけ。置いた指値は「次の回まで」。同じ気配を返し続ければ置いたまま、
    #     変えれば置き直し。約定は interval ごとの値段で判定し、その回の ctx.fills に入る (docs/vps.md)
    #
    # いまの値段: ctx.price (主銘柄。無ければ None) / ctx.prices["別名"]
    # 確定足:     ctx.candles / ctx.closes / ctx.series("別名")  ※確定足が変わるまで同じ中身
    # 覚えておく: ctx.state (永続化される dict。中身が変わった回だけ DB に書くので、毎回は書き換えない)
    # ほかは bots/_template/bot.py と同じ (ctx.position / ctx.equity / ctx.params / ctx.time ...)
    #
    # 戻り値も同じ: 数値 / dict / Decision(...) -> 目標の持ち高比率まで売買、None -> 何もしない
    # (置いてある気配があれば取り消す)。
    # 同じ目標を返し続ければ、差が rebalance_threshold を超えたときだけ発注される
    return None


bot = Bot(
    id="__BOT_ID__",
    instruments={"main": perp("BTC")},  # 現物は spot("BTCUSDT", price_source=("coinbase", "BTC-USD")) など
    interval=5,  # 秒。1 以上。短くするほど価格の取得元を叩くので、流量制限に注意
    timeframe="1m",  # ctx.candles の足。確定足が変わったときだけ取り直す
    lookback=50,
    capital=1000,
    # まずは paper だけ
    deploy=["paper"],
    risk=Risk(max_drawdown=0.2, max_daily_loss=0.05),
    params={},
    strategy=strategy,
)
