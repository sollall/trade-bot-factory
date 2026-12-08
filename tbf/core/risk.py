from __future__ import annotations

from typing import Optional

from tbf.core.bot import Risk
from tbf.core.types import HOUR, Fill

DAILY_LOSS = "daily loss"


def _pct(x: float) -> str:
    return f"{x * 100:.2f}%"


def check_risk(
    risk: Risk, *, equity: float, peak_equity: float, day_start_equity: float, consecutive_losses: int
) -> Optional[str]:
    """上限違反があれば理由を返す"""
    dd = 1 - equity / peak_equity if peak_equity > 0 else 0.0
    if risk.max_drawdown is not None and dd >= risk.max_drawdown:
        return f"drawdown {_pct(dd)} >= limit {_pct(risk.max_drawdown)}"
    if risk.max_daily_loss is not None and day_start_equity > 0:
        loss = 1 - equity / day_start_equity
        if loss >= risk.max_daily_loss:
            return f"{DAILY_LOSS} {_pct(loss)} >= limit {_pct(risk.max_daily_loss)}"
    if risk.max_consecutive_losses is not None and consecutive_losses >= risk.max_consecutive_losses:
        return f"consecutive losses {consecutive_losses} >= limit {risk.max_consecutive_losses}"
    return None


def resume_delay_ms(risk: Risk, breach: str, auto_resumes: int = 0) -> Optional[int]:
    """check_risk の理由 breach で止まったとき、自動で再開するまでの時間 (ms)。None = 自動では再開しない。
    対象は日次損失の停止だけ。ドローダウンの停止まで自動で戻すと歯止めにならない"""
    if risk.daily_loss_resume_hours is None or not breach.startswith(DAILY_LOSS):
        return None
    # auto_resumes = 人間が最後に再開してから、自動で再開した回数。上限を使い切ったら止まったままにする
    if risk.daily_loss_max_resumes is not None and auto_resumes >= risk.daily_loss_max_resumes:
        return None
    return int(risk.daily_loss_resume_hours * HOUR)


def next_consecutive_losses(current: int, fill: Fill) -> int:
    """決済の約定ごとに連敗数を更新する"""
    if not fill.reduce:
        return current
    return 0 if fill.realized_pnl > 0 else current + 1
