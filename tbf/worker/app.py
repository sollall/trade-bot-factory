"""bot を動かす本体。入口 (tbf/server) から DB と HTTP を注入して使う"""

from __future__ import annotations

import hmac
import json
import time
from dataclasses import asdict, dataclass
from typing import Any, Callable, Optional, Sequence
from urllib.parse import parse_qs, quote, urlparse

from tbf.core.bot import Bot
from tbf.core.metrics import compute_metrics
from tbf.http import Http
from tbf.market import VenueMarket, default_markets
from tbf.market.coinbase import EXCHANGE_URL
from tbf.market.hyperliquid import INFO_URL
from tbf.worker.brokers import BinanceBroker, Broker, PaperBroker, RoutingBroker, UnsupportedBroker
from tbf.worker.dashboard import RANGES, BotSummary, drawdown_curve, render_bot_page, render_dashboard
from tbf.worker.db import DB
from tbf.worker.fast import FastCache, fast_tick
from tbf.worker.notify import Notifier
from tbf.worker.ops import EXECUTION_WINDOW_MS, TRADE_FILLS, execution_summary, health, render_metrics, unmanaged_positions
from tbf.worker.runner import Runtime, bots_for_mode, daily_report, fetch_prices, halt, tick
from tbf.worker.signals import parse_signal
from tbf.worker.store import Store

DAILY_CRON = "5 0 * * *"


@dataclass
class Settings:
    mode: str
    # 現物の価格・足の取得元 (COINBASE_URL)。Binance は Workers から取れないので使わない
    # (理由と実測は docs/market-data.md)
    coinbase_url: str = EXCHANGE_URL
    hyperliquid_url: str = INFO_URL
    binance_api_url: str = "https://api.binance.com"
    binance_api_key: Optional[str] = None
    binance_api_secret: Optional[str] = None
    webhook_url: Optional[str] = None
    notify_fills: bool = True
    admin_token: Optional[str] = None
    # 通知の受け口 (POST /api/signals/<bot id>) だけを通すトークン。アラートの送り元に渡すのはこちら
    # (ADMIN_TOKEN を渡すと、送り元が bot の停止・再開までできてしまう)
    signal_token: Optional[str] = None
    # cron が正常に終わるたびに GET する URL (Healthchecks.io / Uptime Kuma の push 監視など。死活監視用)
    heartbeat_url: Optional[str] = None
    # 通知の先頭に付ける名前 (既定は mode)
    instance: Optional[str] = None

    @classmethod
    def from_env(cls, get: Callable[[str], Optional[str]]) -> "Settings":
        mode = get("MODE") or ""
        if mode not in ("paper", "live"):
            raise ValueError(f'MODE must be "paper" or "live" (got "{mode}")')
        return cls(
            mode=mode,
            coinbase_url=get("COINBASE_URL") or EXCHANGE_URL,
            hyperliquid_url=get("HYPERLIQUID_URL") or INFO_URL,
            binance_api_url=get("BINANCE_API_URL") or "https://api.binance.com",
            binance_api_key=get("BINANCE_API_KEY"),
            binance_api_secret=get("BINANCE_API_SECRET"),
            webhook_url=get("WEBHOOK_URL"),
            notify_fills=(get("NOTIFY_FILLS") or "true") == "true",
            admin_token=get("ADMIN_TOKEN"),
            signal_token=get("SIGNAL_TOKEN"),
            heartbeat_url=get("HEARTBEAT_URL"),
            instance=get("INSTANCE"),
        )


@dataclass
class HttpResponse:
    status: int
    body: str
    content_type: str = "application/json"


def _json(data: Any, status: int = 200) -> HttpResponse:
    return HttpResponse(status, json.dumps(data, indent=2, ensure_ascii=False, default=str))


class App:
    def __init__(
        self,
        bots: Sequence[Bot],
        settings: Settings,
        db: DB,
        http: Http,
        markets: Optional[dict[str, VenueMarket]] = None,
        build: str = "dev",
        clock: Optional[Callable[[], int]] = None,
    ) -> None:
        self.settings = settings
        self.build = build
        self.clock = clock or (lambda: int(time.time() * 1000))
        self.fast_cache: FastCache = {}
        self.replace_bots(bots, build)
        self.store = Store(db)
        self.http = http
        self.markets = markets or default_markets(http, settings.coinbase_url, settings.hyperliquid_url)

    def replace_bots(self, bots: Sequence[Bot], build: str) -> None:
        """bot の定義を差し替える (起動時と、VPS のリロード)。口座や strategy_state は DB にあるので引き継がれる"""
        self.build = build
        # ダッシュボード・API・halt/resume・日次レポート・取り残しの検出は全部の bot が対象
        self.bots = bots_for_mode(bots, self.settings.mode)
        # 動かす経路は分ける: 高頻度 bot (interval) は fast_scheduled だけ、それ以外は毎分 tick だけ。
        # 両方で動かすと同じ bot が二重に発注する
        self.fast_bots = [b for b in self.bots if b.interval is not None]
        self.tick_bots = [b for b in self.bots if b.interval is None]
        # 足のキャッシュは bot の定義 (銘柄・足・lookback) に依るので捨てる
        self.fast_cache.clear()

    def _broker(self) -> Broker:
        s = self.settings
        if s.mode == "paper":
            return PaperBroker()
        routes: dict[tuple[str, str], Broker] = {}
        if s.binance_api_key and s.binance_api_secret:
            routes[("binance", "spot")] = BinanceBroker(self.http, s.binance_api_key, s.binance_api_secret, s.binance_api_url)
        else:
            routes[("binance", "spot")] = UnsupportedBroker("BINANCE_API_KEY / BINANCE_API_SECRET が未設定です")
        return RoutingBroker(routes, UnsupportedBroker("この取引所・種類の本番発注は未対応です"))

    def runtime(self, now: int) -> Runtime:
        s = self.settings
        return Runtime(
            mode=s.mode,
            store=self.store,
            markets=self.markets,
            broker=self._broker(),
            notifier=Notifier(self.http, s.webhook_url, s.instance or s.mode),
            now=now,
            notify_fills=s.notify_fills,
            clock=self.clock,
        )

    # ---- cron ----
    async def scheduled(self, cron: str, now: int) -> None:
        rt = self.runtime(now)
        if cron == DAILY_CRON:
            if self.bots:
                await daily_report(self.bots, rt)
            await self._report_unmanaged(rt)
            return
        started = self.clock()
        errors = await tick(self.tick_bots, rt)
        # bot が 0 個でも記録する (Worker 自体が動いていることの証明)
        await self.store.save_heartbeat(now, self.build, len(self.bots), errors, self.clock() - started, started - now)
        if self.settings.heartbeat_url:
            try:
                await self.http.request("GET", self.settings.heartbeat_url)
            except Exception as e:  # noqa: BLE001
                print("heartbeat ping failed", e)

    async def fast_scheduled(self, now: int, due: Sequence[Bot]) -> None:
        """高頻度 bot の 1 回分 (VPS のループから呼ぶ)。now はその回の予定時刻 (ms)。
        heartbeat は書かない (/healthz が見るのは毎分 tick)"""
        await fast_tick(due, self.runtime(now), self.fast_cache)

    async def _report_unmanaged(self, rt: Runtime) -> None:
        """デプロイから外れたのに持ち高が残っている bot を毎日知らせる"""
        rows = await self.store.db.query("SELECT bot_id, portfolio, qty FROM bot_state")
        left = unmanaged_positions(rows, [b.id for b in self.bots])
        if left:
            items = "; ".join(f"{b} {pos}" for b, pos in left.items())
            await rt.notifier.send(f":rotating_light: デプロイされていない bot に持ち高が残っています (手動で処理してください): {items}")

    # ---- HTTP ----
    def _authorized(self, headers: dict[str, str], query: dict[str, list[str]]) -> bool:
        token = self.settings.admin_token
        if not token:
            return True
        auth = headers.get("authorization", "")
        given = auth[7:] if auth.startswith("Bearer ") else (query.get("token") or [""])[0]
        return hmac.compare_digest(given, token)

    async def _summary(self, bot: Bot, now: int) -> BotSummary:
        row = await self.store.get(bot.id)
        curve = await self.store.equity(bot.id)
        fills = await self.store.fills(bot.id)
        return BotSummary(
            bot=bot,
            row=row,
            equity=row.equity(bot) if row else bot.capital,
            metrics=compute_metrics(curve, fills),
            curve=[p for p in curve if p.time >= now - 30 * 86_400_000],
        )

    async def _with_holdings(self, bot: Bot) -> Bot:
        """any_instrument の bot は、持っている銘柄を instruments に入れる (ほかの bot はそのまま)"""
        row = await self.store.get(bot.id) if bot.any_instrument else None
        return bot.focused(row.load_portfolio(bot).holdings) if row else bot

    async def _prices(self, bot: Bot, now: int) -> dict[str, float]:
        bot = await self._with_holdings(bot)
        by_venue = await fetch_prices([bot], self.runtime(now))
        return {a: by_venue.get(i.price_venue, {}).get(i.price_symbol, 0.0) for a, i in bot.instruments.items()}

    def _signal_authorized(self, headers: dict[str, str], query: dict[str, list[str]]) -> bool:
        """通知の受け口は SIGNAL_TOKEN で通す (ADMIN_TOKEN があればそれでも通る)。
        SIGNAL_TOKEN だけ設定されているときも、トークンなしでは通さない"""
        token = self.settings.signal_token
        if not token:
            return self._authorized(headers, query)
        auth = headers.get("authorization", "")
        given = auth[7:] if auth.startswith("Bearer ") else (query.get("token") or [""])[0]
        if hmac.compare_digest(given.encode(), token.encode()):
            return True
        return bool(self.settings.admin_token) and self._authorized(headers, query)

    async def _receive_signal(self, bot_id: str, body: str, query: dict[str, list[str]], now: int) -> HttpResponse:
        """通知を貯める。戦略に渡るのは、その bot が次に動く回 (高頻度 bot なら interval 秒以内)。
        ここでは売買しない。どの銘柄に来たかを後で調べられるよう、bot が扱わない銘柄の通知も残す"""
        bot = next((b for b in self.bots if b.id == bot_id), None)
        if not bot:
            return _json({"error": "bot not found"}, 404)
        symbol, data = parse_signal(body, query)
        if not symbol:
            return _json({"error": "symbol が読めません (JSON の symbol か、DOGEUSDT のような銘柄を含む本文か、?symbol= で渡してください)"}, 400)
        await self.store.add_signal(bot.id, symbol, data, now)
        return _json({"ok": True, "symbol": symbol, "tradable": bot.instrument(symbol) is not None})

    async def handle(
        self, method: str, url: str, headers: dict[str, str], now: Optional[int] = None, body: str = ""
    ) -> HttpResponse:
        now = now if now is not None else int(time.time() * 1000)
        u = urlparse(url)
        query = parse_qs(u.query)
        sig = [p for p in u.path.split("/") if p]
        if method == "POST" and len(sig) == 3 and sig[:2] == ["api", "signals"]:
            # 通知の受け口。トークンが別なので、下の認証より先に見る
            if not self._signal_authorized({k.lower(): v for k, v in headers.items()}, query):
                return HttpResponse(401, "unauthorized", "text/plain")
            return await self._receive_signal(sig[2], body, query, now)
        if method == "GET" and u.path.rstrip("/") == "/healthz":
            # 外部の死活監視とデプロイ後の確認用。成績は含めないので認証なし
            h = health(await self.store.heartbeat(), now, len(self.bots), self.build)
            return _json({"mode": self.settings.mode, "instance": self.settings.instance or self.settings.mode, **h}, 200 if h["ok"] else 503)
        if not self._authorized({k.lower(): v for k, v in headers.items()}, query):
            return HttpResponse(401, "unauthorized", "text/plain")
        parts = [p for p in u.path.split("/") if p]
        label = self.settings.instance or self.settings.mode
        # `?token=` で開いたときは、ページ内のリンクにも同じトークンを引き継ぐ
        link_qs = f"?token={quote(query['token'][0], safe='')}" if query.get("token") else ""

        if method == "GET" and not parts:
            items = [await self._summary(b, now) for b in self.bots]
            hb = await self.store.heartbeat()
            h = health(hb, now, len(self.bots), self.build)
            if hb:
                h["duration_sec"] = int(hb.get("duration_ms") or 0) / 1000
            page = render_dashboard(
                label, items, h, await self.store.events(None, 20), link_qs,
                errors_1h=await self.store.error_counts(now - 3_600_000),
                unmanaged=unmanaged_positions([asdict(r) for r in await self.store.rows()], [b.id for b in self.bots]),
                execution=execution_summary(await self.store.execution_rows(now - EXECUTION_WINDOW_MS)),
            )
            return HttpResponse(200, page, "text/html; charset=utf-8")
        if method == "GET" and len(parts) == 2 and parts[0] == "bots":
            bot = next((b for b in self.bots if b.id == parts[1]), None)
            if not bot:
                return HttpResponse(404, "bot not found", "text/plain")
            range_key = (query.get("range") or ["30d"])[0]
            if range_key not in RANGES:
                range_key = "30d"
            row = await self.store.get(bot.id)
            curve = await self.store.equity(bot.id)
            since = now - RANGES[range_key] * 86_400_000 if RANGES[range_key] else 0
            s = BotSummary(
                bot=bot,
                row=row,
                equity=row.equity(bot) if row else bot.capital,
                metrics=compute_metrics(curve, await self.store.fills(bot.id)),
                curve=[p for p in curve if p.time >= since],
            )
            fills = list(reversed(await self.store.fill_rows(bot.id, 30)))
            page = render_bot_page(
                label, s, fills, await self.store.events(bot.id, 30), range_key, link_qs,
                drawdown=drawdown_curve(curve, since),
                execution=execution_summary(await self.store.execution_rows(now - EXECUTION_WINDOW_MS, bot.id)).get(bot.id),
                errors_1h=(await self.store.error_counts(now - 3_600_000)).get(bot.id, 0),
            )
            return HttpResponse(200, page, "text/html; charset=utf-8")
        if method == "GET" and parts == ["metrics"]:
            text = render_metrics(
                self.settings.mode, self.build, now, self.bots, await self.store.rows(),
                await self.store.heartbeat(), await self.store.error_counts(now - 3_600_000),
                execution_summary(await self.store.execution_rows(now - EXECUTION_WINDOW_MS)),
                signal_stats=await self.store.signal_stats(now - 86_400_000),
                signals=await self.store.recent_signals(now - 7 * 86_400_000),
                fills={b.id: await self.store.fill_rows(b.id, TRADE_FILLS) for b in self.bots},
            )
            return HttpResponse(200, text, "text/plain; version=0.0.4")
        if not parts or parts[0] != "api":
            return HttpResponse(404, "not found", "text/plain")

        if method == "GET" and parts[1:] == ["bots"]:
            execution = execution_summary(await self.store.execution_rows(now - EXECUTION_WINDOW_MS))
            out = []
            for b in self.bots:
                s = await self._summary(b, now)
                out.append(
                    {
                        "id": b.id,
                        "instruments": {a: str(i) for a, i in b.instruments.items()},
                        "any_symbol": b.any_instrument is not None,
                        "status": s.row.status if s.row else "pending",
                        "equity": s.equity,
                        "metrics": s.metrics.to_dict(),
                        "execution": execution.get(b.id),
                    }
                )
            return _json(out)
        if method == "POST" and parts[1:] == ["tick"]:
            await tick(self.tick_bots, self.runtime(now))  # 高頻度 bot は VPS のループだけが動かす
            return _json({"ok": True})
        if method == "GET" and parts[1:] == ["events"]:
            return _json(await self.store.events(None, 100))

        if len(parts) >= 3 and parts[1] == "bots":
            bot = next((b for b in self.bots if b.id == parts[2]), None)
            if not bot:
                return _json({"error": "bot not found"}, 404)
            action = parts[3] if len(parts) > 3 else None

            if method == "GET" and action is None:
                s = await self._summary(bot, now)
                return _json(
                    {
                        "id": bot.id,
                        "description": bot.description,
                        "instruments": {a: str(i) for a, i in bot.instruments.items()},
                        "any_symbol": bot.any_instrument is not None,
                        "timeframe": bot.timeframe,
                        "leverage": bot.leverage,
                        "params": bot.params,
                        "risk": asdict(bot.risk),
                        "state": s.row.to_dict() if s.row else None,
                        "equity": s.equity,
                        "metrics": s.metrics.to_dict(),
                        "execution": execution_summary(await self.store.execution_rows(now - EXECUTION_WINDOW_MS, bot.id)).get(bot.id),
                        "recent_fills": list(reversed(await self.store.fill_rows(bot.id, 50))),
                        "events": await self.store.events(bot.id, 50),
                    }
                )
            if method == "GET" and action == "signals":
                return _json(await self.store.signal_rows(bot.id, 100))
            if method == "POST" and action == "halt":
                await self.store.get_or_init(bot, now)
                flatten = (query.get("flatten") or [""])[0] == "true"
                await halt(await self._with_holdings(bot), "manual", flatten, await self._prices(bot, now), self.runtime(now))
                return _json({"ok": True, "flatten": flatten})
            if method == "POST" and action == "resume":
                row = await self.store.get(bot.id)
                if not row:
                    return _json({"error": "bot has not run yet"}, 400)
                prices = {a: p for a, p in (await self._prices(bot, now)).items() if p > 0}
                await self.store.resume(bot.id, row.equity(bot, prices), now)
                await self.store.add_event(bot.id, "info", "resumed", now)
                return _json({"ok": True})
        return _json({"error": "not found"}, 404)
