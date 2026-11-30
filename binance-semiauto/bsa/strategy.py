"""Estrategia al estilo Freqtrade: indicadores -> señal de entrada -> señal de salida.

Reglas (configurables en config.json > strategy):
  ENTRADA: EMA rápida cruza por encima de la lenta en la última vela CERRADA,
           RSI entre rsi_entry_min y rsi_entry_max, y volumen > su media.
  SALIDA:  EMA rápida cruza por debajo de la lenta, o RSI > rsi_exit.
  Además, stoploss y minimal_roi (en risk.py) cierran posiciones.

Filtros opcionales (si faltan, el comportamiento es el original):
  trend_ema (int, 0 = apagado): solo entra si el cierre está por encima de la EMA de tendencia.
  use_exit_signal (bool, por defecto true): si es false, solo salen stoploss y minimal_roi.

Regla de oro anti look-ahead: solo se usan velas cerradas. La vela en curso se descarta.
"""


def ema(values, n):
    out, k, prev = [], 2 / (n + 1), None
    for i, v in enumerate(values):
        if i < n - 1:
            out.append(None)
            continue
        prev = sum(values[:n]) / n if prev is None else v * k + prev * (1 - k)
        out.append(prev)
    return out


def rsi(values, n=14):
    out = [None] * len(values)
    if len(values) <= n:
        return out
    gains = [max(values[i] - values[i - 1], 0) for i in range(1, len(values))]
    losses = [max(values[i - 1] - values[i], 0) for i in range(1, len(values))]
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    for i in range(n, len(values)):
        if i > n:
            ag = (ag * (n - 1) + gains[i - 1]) / n
            al = (al * (n - 1) + losses[i - 1]) / n
        out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def sma(values, n):
    return [None if i < n - 1 else sum(values[i - n + 1:i + 1]) / n for i in range(len(values))]


def closed_only(candles, now_ms):
    return [c for c in candles if c["close_t"] < now_ms]


def populate(candles, p):
    closes = [c["c"] for c in candles]
    vols = [c["v"] for c in candles]
    ef, es = ema(closes, p["ema_fast"]), ema(closes, p["ema_slow"])
    r, vm = rsi(closes, p["rsi_period"]), sma(vols, p["volume_ma"])
    tn = p.get("trend_ema") or 0
    tr = ema(closes, tn) if tn else [None] * len(closes)
    use_exit = p.get("use_exit_signal", True)
    rows = []
    for i, c in enumerate(candles):
        row = dict(c, ema_fast=ef[i], ema_slow=es[i], rsi=r[i], vol_ma=vm[i], trend=tr[i],
                   enter=False, exit=False)
        if i > 0 and None not in (ef[i], es[i], ef[i - 1], es[i - 1], r[i], vm[i]) \
                and (not tn or tr[i] is not None):
            cross_up = ef[i - 1] <= es[i - 1] and ef[i] > es[i]
            cross_dn = ef[i - 1] >= es[i - 1] and ef[i] < es[i]
            row["enter"] = (cross_up and p["rsi_entry_min"] <= r[i] <= p["rsi_entry_max"]
                            and c["v"] > vm[i] and (not tn or c["c"] > tr[i]))
            row["exit"] = use_exit and (cross_dn or r[i] > p["rsi_exit"])
        rows.append(row)
    return rows


def min_candles(p):
    return max(p["ema_slow"], p["rsi_period"], p["volume_ma"], p.get("trend_ema") or 0) * 3


def explain(row):
    def f(x):
        return "n/d" if x is None else round(x, 4)
    return {"close": row["c"], "ema_fast": f(row["ema_fast"]), "ema_slow": f(row["ema_slow"]),
            "rsi": f(row["rsi"]), "trend_ema": f(row.get("trend")), "volume": round(row["v"], 4), "volume_ma": f(row["vol_ma"]),
            "entry_signal": row["enter"], "exit_signal": row["exit"]}
