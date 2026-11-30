"""Carga y valida la configuración. Falla cerrado: ante cualquier duda, no opera."""
import json
import os

MODES = ("dry_run", "testnet", "live")
TIMEFRAMES = {"5m": 5, "15m": 15, "30m": 30, "1h": 60, "2h": 120, "4h": 240, "1d": 1440}

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_CONFIG = os.path.join(ROOT, "config.json")
DEFAULT_STATE_DIR = os.path.join(ROOT, "state")


class ConfigError(ValueError):
    pass


def load(path=None):
    path = path or os.environ.get("BSA_CONFIG") or DEFAULT_CONFIG
    if not os.path.exists(path):
        raise ConfigError("No existe %s. Copie config.example.json a config.json." % path)
    with open(path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    validate(cfg)
    if cfg.get("active_scenario"):
        from . import scenarios  # import local: scenarios depende de config
        try:
            cfg = scenarios.apply(cfg, cfg["active_scenario"])
        except ValueError as e:
            raise ConfigError(str(e))
        cfg["_scenario"] = cfg["active_scenario"]
    cfg["_path"] = path
    cfg["_state_dir"] = os.environ.get("BSA_STATE_DIR") or DEFAULT_STATE_DIR
    return cfg


def validate(cfg):
    def need(cond, msg):
        if not cond:
            raise ConfigError(msg)

    need(cfg.get("mode") in MODES, "mode debe ser uno de %s" % (MODES,))
    if cfg["mode"] == "live":
        need(cfg.get("live_confirmed") is True,
             "mode=live exige live_confirmed=true en config.json (confirmación consciente).")
    need(cfg.get("timeframe") in TIMEFRAMES, "timeframe no soportado")
    wl = cfg.get("pair_whitelist") or []
    need(wl and all(isinstance(p, str) and p.isupper() and p.endswith(cfg.get("quote", "USDT"))
                    for p in wl), "pair_whitelist vacía o con pares fuera de la moneda base")
    stake, cap = cfg.get("stake_amount"), cfg.get("max_order_usdt")
    need(isinstance(stake, (int, float)) and stake > 0, "stake_amount debe ser > 0")
    need(isinstance(cap, (int, float)) and cap >= stake, "max_order_usdt debe ser >= stake_amount")
    need(isinstance(cfg.get("max_open_trades"), int) and cfg["max_open_trades"] >= 1,
         "max_open_trades debe ser entero >= 1")
    sl = cfg.get("stoploss")
    need(isinstance(sl, (int, float)) and -0.5 <= sl < 0,
         "stoploss es obligatorio, negativo y no peor que -0.5 (ej. -0.03)")
    roi = cfg.get("minimal_roi") or {}
    need(roi and all(k.isdigit() for k in roi), "minimal_roi requiere claves en minutos ('0', '240'...)")
    p = cfg.get("protections") or {}
    need(p.get("max_daily_loss_usdt", 0) > 0, "protections.max_daily_loss_usdt es obligatorio")
    need(p.get("max_orders_per_day", 0) >= 1, "protections.max_orders_per_day es obligatorio")
    need(cfg.get("ticket_ttl_seconds", 0) > 0, "ticket_ttl_seconds es obligatorio")
    need(0 < cfg.get("max_price_drift_pct", 0) < 0.05, "max_price_drift_pct entre 0 y 0.05")
    rp = cfg.get("risk_per_trade_pct")
    need(rp is None or (isinstance(rp, (int, float)) and 0 < rp <= 0.05),
         "risk_per_trade_pct debe estar entre 0 y 0.05 (ej. 0.01 = arriesgar 1% del capital por operación)")
    need(cfg.get("active_scenario") is None or isinstance(cfg["active_scenario"], str),
         "active_scenario debe ser el nombre de un archivo de scenarios/ (sin .json)")
