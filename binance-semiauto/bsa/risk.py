"""Gestión de riesgo con las "protections" de Freqtrade, como límites duros.

Estos chequeos corren en el servidor, no en el modelo: Claude no puede saltárselos.
"""
from .config import TIMEFRAMES

HOUR = 3600 * 1000


def day_start(now):
    return now - now % (24 * HOUR)


def roi_target(cfg, minutes_open):
    """minimal_roi: {'0': 0.04, '240': 0.02} -> objetivo vigente según minutos abiertos."""
    best = None
    for k in sorted(cfg["minimal_roi"], key=int):
        if minutes_open >= int(k):
            best = cfg["minimal_roi"][k]
    return best


def exit_reasons(cfg, trade, price, row, now):
    reasons = []
    pct = price / trade["open_rate"] - 1
    if pct <= cfg["stoploss"]:
        reasons.append("stoploss (%.2f%%)" % (pct * 100))
    target = roi_target(cfg, (now - trade["open_ts"]) / 60000)
    if target is not None and pct >= target:
        reasons.append("roi (%.2f%% >= %.2f%%)" % (pct * 100, target * 100))
    if row and row.get("exit"):
        reasons.append("exit_signal")
    return reasons


def active_locks(ledger, now, pair=None):
    return [l for l in ledger.s["locks"] if l["until"] > now and (l["pair"] in ("*", pair))]


def add_lock(ledger, pair, until, reason):
    ledger.s["locks"].append({"pair": pair, "until": until, "reason": reason})
    ledger.audit("lock", pair=pair, until=until, reason=reason)


def evaluate_protections(ledger, cfg, now, capital):
    """Crea bloqueos si se dispara StoplossGuard o MaxDrawdown (idempotente)."""
    p = cfg["protections"]
    closed = ledger.closed_trades()
    sg = p.get("stoploss_guard")
    if sg:
        recent = [t for t in closed if t["close_ts"] >= now - sg["lookback_hours"] * HOUR
                  and t["exit_reason"].startswith("stoploss")]
        if len(recent) >= sg["trade_limit"] and not any(
                l["reason"].startswith("StoplossGuard") for l in active_locks(ledger, now)):
            add_lock(ledger, "*", now + sg["stop_hours"] * HOUR,
                     "StoplossGuard: %d stoploss en %dh" % (len(recent), sg["lookback_hours"]))
    md = p.get("max_drawdown")
    if md and capital > 0:
        recent = sorted((t for t in closed if t["close_ts"] >= now - md["lookback_hours"] * HOUR),
                        key=lambda t: t["close_ts"])
        cum, peak, dd = 0.0, 0.0, 0.0
        for t in recent:
            cum += t["profit_abs"]
            peak = max(peak, cum)
            dd = max(dd, peak - cum)
        if dd / capital >= md["max_pct"] and not any(
                l["reason"].startswith("MaxDrawdown") for l in active_locks(ledger, now)):
            add_lock(ledger, "*", now + md["stop_hours"] * HOUR,
                     "MaxDrawdown: %.1f%% en %dh" % (100 * dd / capital, md["lookback_hours"]))


def entry_blockers(ledger, cfg, pair, stake, now, capital):
    """Lista de motivos que IMPIDEN abrir. Lista vacía = permitido."""
    p = cfg["protections"]
    b = []
    if ledger.s.get("halted"):
        b.append("Kill switch activo: %s" % ledger.s["halted"])
    if pair not in cfg["pair_whitelist"]:
        b.append("%s no está en pair_whitelist" % pair)
    opens = ledger.open_trades()
    if any(t["pair"] == pair for t in opens):
        b.append("Ya hay una operación abierta en %s" % pair)
    if len(opens) >= cfg["max_open_trades"]:
        b.append("max_open_trades alcanzado (%d)" % cfg["max_open_trades"])
    if stake > cfg["max_order_usdt"]:
        b.append("Monto %.2f supera max_order_usdt %.2f" % (stake, cfg["max_order_usdt"]))
    if stake > capital:
        b.append("Saldo insuficiente: %.2f disponible" % capital)
    today = day_start(now)
    if len(ledger.orders_since(today)) >= p["max_orders_per_day"]:
        b.append("max_orders_per_day alcanzado (%d)" % p["max_orders_per_day"])
    loss_today = -sum(t["profit_abs"] for t in ledger.closed_trades() if t["close_ts"] >= today)
    if loss_today >= p["max_daily_loss_usdt"]:
        b.append("Pérdida del día %.2f >= max_daily_loss_usdt %.2f" % (loss_today, p["max_daily_loss_usdt"]))
    cd = p.get("cooldown_candles", 0) * TIMEFRAMES[cfg["timeframe"]] * 60000
    last = [t for t in ledger.closed_trades() if t["pair"] == pair]
    if cd and last and max(t["close_ts"] for t in last) + cd > now:
        b.append("Cooldown activo en %s" % pair)
    evaluate_protections(ledger, cfg, now, capital)
    for l in active_locks(ledger, now, pair):
        b.append("Bloqueo: %s" % l["reason"])
    return b
