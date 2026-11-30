"""Backtesting conservador (buenas prácticas de Freqtrade):
- señal en vela cerrada i, entrada al OPEN de la vela i+1 (sin look-ahead);
- dentro de una vela se evalúa primero el stop (supuesto pesimista), luego el ROI;
- comisiones en entrada y salida + slippage;
- cooldown y protections (StoplossGuard, MaxDrawdown, pérdida diaria, órdenes por día)
  simuladas igual que en vivo, por par;
- drawdown sobre la curva de capital marcada a mercado (incluye la pérdida flotante), en USDT
  y en % del capital;
- comparación contra comprar y mantener;
- walk_forward(): optimizar en un tramo y validar en otro (fuera de muestra);
- montecarlo(): rango probable de resultados remuestreando las operaciones.
"""
import random

from . import risk, strategy
from .config import TIMEFRAMES

HOUR = 3600 * 1000
DAY = 24 * HOUR


def _protections(cfg, tf_ms):
    p = cfg.get("protections") or {}
    return {
        "cooldown": p.get("cooldown_candles", 0) * tf_ms,
        "sg": p.get("stoploss_guard"),
        "md": p.get("max_drawdown"),
        "daily_loss": p.get("max_daily_loss_usdt"),
        "orders_day": p.get("max_orders_per_day"),
    }


def run(candles, cfg, stake=None, start_ms=None, end_ms=None, protections=True):
    """Backtest de un par. start_ms/end_ms limitan el tramo operado (las velas previas sirven de
    calentamiento de indicadores). protections=False reproduce el backtest original."""
    p = cfg["strategy"]
    stake = float(stake or cfg["stake_amount"])
    capital = float(cfg.get("dry_run_wallet") or stake)
    fee, slip, sl = cfg["fee"], cfg.get("slippage", 0.0), cfg["stoploss"]
    tf_ms = TIMEFRAMES[cfg["timeframe"]] * 60000
    pr = _protections(cfg, tf_ms)
    if not protections:
        pr = {"cooldown": pr["cooldown"], "sg": None, "md": None, "daily_loss": None, "orders_day": None}
    rows = strategy.populate(candles, p)
    warm = strategy.min_candles(p)
    first_i = warm
    if start_ms is not None:
        first_i = max(warm, next((i for i, r in enumerate(rows) if r["t"] >= start_ms), len(rows)))
    last_i = len(rows) - 1
    if end_ms is not None:
        last_i = min(last_i, max(first_i, next((i for i, r in enumerate(rows) if r["t"] >= end_ms),
                                                 len(rows)) - 1))
    if last_i - first_i < 2:
        return _empty(len(rows))

    trades, pos, next_ok, lock_until = [], None, 0, 0
    orders_by_day, mtm = {}, []

    def close(i, price, reason):
        nonlocal pos, next_ok
        proceeds = pos["qty"] * price * (1 - slip) * (1 - fee)
        pnl = proceeds - stake
        if reason == "roi" and pnl <= 0:
            reason = "roi_sin_ganancia"
        trades.append({"open_t": pos["t"], "close_t": rows[i]["t"], "open": pos["rate"],
                       "close": price, "pnl": pnl, "pct": pnl / stake * 100, "reason": reason,
                       "candles": i - pos["i"]})
        pos, next_ok = None, rows[i]["t"] + pr["cooldown"]
        _bump(orders_by_day, rows[i]["t"])

    def blocked(t):
        if t < next_ok or t < lock_until:
            return True
        day = t - t % DAY
        if pr["orders_day"] and orders_by_day.get(day, 0) + 1 > pr["orders_day"]:
            return True
        if pr["daily_loss"]:
            lost = -sum(x["pnl"] for x in trades if x["close_t"] >= day)
            if lost >= pr["daily_loss"]:
                return True
        return False

    def update_locks(t):
        nonlocal lock_until
        sg, md = pr["sg"], pr["md"]
        if sg:
            n = sum(1 for x in trades if x["close_t"] >= t - sg["lookback_hours"] * HOUR
                    and x["reason"] == "stoploss")
            if n >= sg["trade_limit"] and lock_until <= t:
                lock_until = t + sg["stop_hours"] * HOUR
        if md and capital > 0:
            cum = peak = dd = 0.0
            for x in trades:
                if x["close_t"] >= t - md["lookback_hours"] * HOUR:
                    cum += x["pnl"]
                    peak = max(peak, cum)
                    dd = max(dd, peak - cum)
            if dd / capital >= md["max_pct"] and lock_until <= t:
                lock_until = t + md["stop_hours"] * HOUR

    realized, in_market = 0.0, 0
    for i in range(first_i, last_i):
        r = rows[i]
        just_closed = False
        if pos:
            stop = pos["rate"] * (1 + sl)
            target = risk.roi_target(cfg, (r["t"] + tf_ms - pos["t"]) / 60000)
            if r["l"] <= stop:
                close(i, min(stop, r["o"]), "stoploss")
            elif target is not None and r["h"] >= pos["rate"] * (1 + target):
                close(i, max(pos["rate"] * (1 + target), r["o"]), "roi")
            elif r["exit"]:
                close(i + 1, rows[i + 1]["o"], "exit_signal")
                just_closed = True
            if not pos:
                realized = sum(x["pnl"] for x in trades)
                update_locks(r["t"])
        if not just_closed and not pos and r["enter"] and not blocked(rows[i + 1]["t"]):
            rate = rows[i + 1]["o"] * (1 + slip)
            pos = {"t": rows[i + 1]["t"], "i": i + 1, "rate": rate, "qty": stake / rate * (1 - fee)}
            _bump(orders_by_day, rows[i + 1]["t"])
        floating = 0.0
        if pos and pos["i"] <= i:
            floating = pos["qty"] * r["l"] * (1 - fee) - stake  # peor punto de la vela
            in_market += 1
        mtm.append(realized + floating)
    if pos:
        close(last_i, rows[last_i]["c"], "fin_del_periodo")
    equity = sum(t["pnl"] for t in trades)
    mtm.append(equity)
    return _report(rows, trades, mtm, first_i, last_i, stake, capital, fee, slip, in_market)


def _bump(d, t):
    d[t - t % DAY] = d.get(t - t % DAY, 0) + 1


def _empty(n):
    return {"velas": n, "operaciones": 0, "ganadoras": 0, "win_rate_pct": 0, "pnl_total_usdt": 0,
            "pnl_sobre_stake_pct": 0, "profit_factor": None, "max_drawdown_usdt": 0,
            "nota": "Sin datos suficientes en el tramo pedido.", "ultimas_operaciones": [], "_trades": []}


def _report(rows, trades, mtm, first_i, last_i, stake, capital, fee, slip, in_market):
    equity = sum(t["pnl"] for t in trades)
    peak = mdd = 0.0
    for e in mtm:
        peak = max(peak, e)
        mdd = max(mdd, peak - e)
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    gross_win = sum(t["pnl"] for t in wins)
    gross_loss = -sum(t["pnl"] for t in losses)
    streak = worst_streak = 0
    for t in trades:
        streak = 0 if t["pnl"] > 0 else streak + 1
        worst_streak = max(worst_streak, streak)
    first, last = rows[first_i]["o"], rows[last_i]["c"]
    bh_peak, bh_dd = 0.0, 0.0
    for r in rows[first_i:last_i + 1]:
        bh_peak = max(bh_peak, r["h"])
        bh_dd = max(bh_dd, 1 - r["l"] / bh_peak)
    years = max((rows[last_i]["t"] - rows[first_i]["t"]) / (365 * DAY), 1e-9)
    by_reason = {}
    for t in trades:
        by_reason[t["reason"]] = by_reason.get(t["reason"], 0) + 1
    n = len(trades)
    return {
        "velas": last_i - first_i + 1, "desde": rows[first_i]["t"], "hasta": rows[last_i]["t"],
        "operaciones": n, "operaciones_por_anio": round(n / years, 1),
        "ganadoras": len(wins), "win_rate_pct": round(100 * len(wins) / n, 1) if n else 0,
        "pnl_total_usdt": round(equity, 2), "pnl_sobre_stake_pct": round(100 * equity / stake, 2),
        "pnl_anual_sobre_stake_pct": round(100 * equity / stake / years, 2),
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else None,
        "expectativa_por_operacion_pct": round(100 * equity / stake / n, 3) if n else 0,
        "ganancia_media_usdt": round(gross_win / len(wins), 4) if wins else 0,
        "perdida_media_usdt": round(gross_loss / len(losses), 4) if losses else 0,
        "racha_perdedora_max": worst_streak,
        "max_drawdown_usdt": round(mdd, 2),
        "max_drawdown_pct_stake": round(100 * mdd / stake, 2),
        "max_drawdown_pct_capital": round(100 * mdd / capital, 2),
        "costos_usdt": round(n * stake * 2 * (fee + slip), 2),
        "tiempo_en_mercado_pct": round(100 * in_market / max(last_i - first_i, 1), 1),
        "duracion_media_velas": round(sum(t["candles"] for t in trades) / n, 1) if n else 0,
        "salidas_por_motivo": by_reason,
        "comprar_y_mantener_pct": round((last / first - 1) * 100, 2),
        "comprar_y_mantener_drawdown_pct": round(100 * bh_dd, 1),
        "nota": "Rentabilidad pasada no garantiza resultados. Valide en dry_run/testnet antes de usar dinero real.",
        "ultimas_operaciones": [{k: (round(v, 4) if isinstance(v, float) else v) for k, v in t.items()}
                                for t in trades[-5:]],
        "_trades": trades,
    }


def public(rep):
    """Quita los campos internos (lista completa de operaciones) para devolver por MCP."""
    return {k: v for k, v in rep.items() if not k.startswith("_")}


def walk_forward(candles, cfg, split_ms, stake=None):
    """Mismo set de parámetros en dos tramos: dentro de muestra (antes de split_ms) y fuera de
    muestra (después). Un escenario solo es creíble si gana en ambos."""
    ins = run(candles, cfg, stake, end_ms=split_ms)
    oos = run(candles, cfg, stake, start_ms=split_ms)
    keys = ("operaciones", "win_rate_pct", "pnl_sobre_stake_pct", "pnl_anual_sobre_stake_pct",
            "profit_factor", "max_drawdown_pct_stake")
    return {"dentro_de_muestra": {k: ins.get(k) for k in keys},
            "fuera_de_muestra": {k: oos.get(k) for k in keys},
            "robusto": bool(ins.get("pnl_total_usdt", 0) > 0 and oos.get("pnl_total_usdt", 0) > 0)}


def montecarlo(trades, stake, n_trades, sims=2000, seed=7):
    """Remuestrea (con reemplazo) los % de las operaciones para estimar el rango de resultados de
    los próximos n_trades. Devuelve percentiles del PnL acumulado y del drawdown, en % del stake."""
    if not trades or n_trades <= 0:
        return None
    rnd = random.Random(seed)
    pcts = [t["pnl"] / stake for t in trades]
    finals, dds = [], []
    for _ in range(sims):
        eq = peak = dd = 0.0
        for _ in range(n_trades):
            eq += rnd.choice(pcts)
            peak = max(peak, eq)
            dd = max(dd, peak - eq)
        finals.append(eq)
        dds.append(dd)
    finals.sort()
    dds.sort()

    def q(a, x):
        return round(100 * a[min(len(a) - 1, int(x * len(a)))], 1)

    return {"operaciones_simuladas": n_trades, "simulaciones": sims,
            "pnl_pct_stake": {"p5": q(finals, 0.05), "p25": q(finals, 0.25), "p50": q(finals, 0.5),
                              "p75": q(finals, 0.75), "p95": q(finals, 0.95)},
            "prob_perdida_pct": round(100 * sum(1 for f in finals if f <= 0) / sims, 1),
            "drawdown_pct_stake": {"p50": q(dds, 0.5), "p95": q(dds, 0.95)}}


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
