"""Backtesting conservador (buenas prácticas de Freqtrade):
- señal en vela cerrada i, entrada al OPEN de la vela i+1 (sin look-ahead);
- dentro de una vela se evalúa primero el stop (supuesto pesimista), luego el ROI;
- comisiones en entrada y salida + slippage;
- cooldown tras cada cierre; comparación contra comprar y mantener.
"""
from . import risk, strategy
from .config import TIMEFRAMES


def run(candles, cfg, stake=None):
    p = cfg["strategy"]
    stake = float(stake or cfg["stake_amount"])
    fee, slip, sl = cfg["fee"], cfg.get("slippage", 0.0), cfg["stoploss"]
    tf_ms = TIMEFRAMES[cfg["timeframe"]] * 60000
    cooldown = cfg["protections"].get("cooldown_candles", 0) * tf_ms
    rows = strategy.populate(candles, p)
    warm = strategy.min_candles(p)
    trades, pos, next_ok = [], None, 0

    def close(i, price, reason):
        nonlocal pos, next_ok
        proceeds = pos["qty"] * price * (1 - slip) * (1 - fee)
        pnl = proceeds - stake
        trades.append({"open_t": pos["t"], "close_t": rows[i]["t"], "open": pos["rate"],
                       "close": price, "pnl": pnl, "pct": pnl / stake * 100, "reason": reason,
                       "candles": i - pos["i"]})
        pos, next_ok = None, rows[i]["t"] + cooldown

    for i in range(warm, len(rows) - 1):
        r = rows[i]
        if pos:
            stop = pos["rate"] * (1 + sl)
            target = risk.roi_target(cfg, (r["t"] + tf_ms - pos["t"]) / 60000)
            if r["l"] <= stop:
                close(i, min(stop, r["o"]), "stoploss")
            elif target is not None and r["h"] >= pos["rate"] * (1 + target):
                close(i, max(pos["rate"] * (1 + target), r["o"]), "roi")
            elif r["exit"]:
                close(i + 1, rows[i + 1]["o"], "exit_signal")
                continue
        if not pos and r["enter"] and rows[i + 1]["t"] >= next_ok:
            rate = rows[i + 1]["o"] * (1 + slip)
            pos = {"t": rows[i + 1]["t"], "i": i + 1, "rate": rate, "qty": stake / rate * (1 - fee)}
    if pos:
        close(len(rows) - 1, rows[-1]["c"], "fin_del_periodo")

    equity, peak, mdd = 0.0, 0.0, 0.0
    for t in trades:
        equity += t["pnl"]
        peak = max(peak, equity)
        mdd = max(mdd, peak - equity)
    wins = [t for t in trades if t["pnl"] > 0]
    gross_win = sum(t["pnl"] for t in wins)
    gross_loss = -sum(t["pnl"] for t in trades if t["pnl"] <= 0)
    first, last = rows[warm]["o"], rows[-1]["c"]
    by_reason = {}
    for t in trades:
        by_reason[t["reason"]] = by_reason.get(t["reason"], 0) + 1
    return {
        "velas": len(rows), "operaciones": len(trades),
        "ganadoras": len(wins), "win_rate_pct": round(100 * len(wins) / len(trades), 1) if trades else 0,
        "pnl_total_usdt": round(equity, 2), "pnl_sobre_stake_pct": round(100 * equity / stake, 2),
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else None,
        "max_drawdown_usdt": round(mdd, 2),
        "duracion_media_velas": round(sum(t["candles"] for t in trades) / len(trades), 1) if trades else 0,
        "salidas_por_motivo": by_reason,
        "comprar_y_mantener_pct": round((last / first - 1) * 100, 2),
        "nota": "Rentabilidad pasada no garantiza resultados. Valide en dry_run/testnet antes de usar dinero real.",
        "ultimas_operaciones": [{k: (round(v, 4) if isinstance(v, float) else v) for k, v in t.items()}
                                for t in trades[-5:]],
    }


def download(exchange, pair, interval, days, now_ms):
    tf_ms = TIMEFRAMES[interval] * 60000
    start = now_ms - days * 86400000
    out = []
    while start < now_ms:
        batch = exchange.klines(pair, interval, limit=1000, start_ms=start)
        if not batch:
            break
        out.extend(batch)
        start = batch[-1]["t"] + tf_ms
        if len(batch) < 1000:
            break
    return strategy.closed_only(out, now_ms)
