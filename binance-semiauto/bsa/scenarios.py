"""Escenarios de estrategia guardados en scenarios/*.json.

Un escenario sobreescribe timeframe, stoploss, minimal_roi y parámetros de strategy de config.json
SOLO para backtest. Para operar con uno, copie sus valores a config.json a conciencia.
"""
import copy
import json
import os

from .config import ROOT, validate

DIR = os.path.join(ROOT, "scenarios")
KEYS = ("timeframe", "stoploss", "minimal_roi")


def names():
    if not os.path.isdir(DIR):
        return []
    return sorted(f[:-5] for f in os.listdir(DIR) if f.endswith(".json"))


def load(name):
    if name not in names():
        raise ValueError("Escenario desconocido: %s. Disponibles: %s" % (name, ", ".join(names())))
    with open(os.path.join(DIR, name + ".json"), encoding="utf-8") as fh:
        return json.load(fh)


def apply(cfg, name):
    sc = load(name)
    out = copy.deepcopy(cfg)
    for k in KEYS:
        if k in sc:
            out[k] = sc[k]
    out["strategy"] = dict(out["strategy"], **sc.get("strategy", {}))
    validate(out)
    return out


def summary():
    items = []
    for n in names():
        sc = load(n)
        items.append({"escenario": n, "descripcion": sc.get("descripcion", ""),
                      "timeframe": sc.get("timeframe"), "validacion": sc.get("validacion", {})})
    return items
