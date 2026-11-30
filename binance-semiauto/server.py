#!/usr/bin/env python3
"""Servidor MCP (stdio, JSON-RPC 2.0) sin dependencias externas.

Herramientas de LECTURA: status, analyze, backtest, scenarios, sync_stops
Herramientas que PREPARAN: propose_entry, propose_exit, cancel_ticket, halt
Herramientas que MUEVEN DINERO: execute_ticket  (configure su cliente para pedir aprobación SIEMPRE)
"""
import json
import os
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from bsa import backtest, config, scenarios, strategy  # noqa: E402
from bsa.engine import Engine, EngineError  # noqa: E402
from bsa.exchange import ExchangeError  # noqa: E402
from bsa.ledger import now_ms  # noqa: E402

PROTOCOL = "2025-06-18"

S = lambda **props: {"type": "object", "properties": props, "additionalProperties": False}  # noqa: E731
STR = {"type": "string"}
NUM = {"type": "number"}

TOOLS = [
    ("status", "Estado: modo (dry_run/testnet/live), saldo, operaciones abiertas, bloqueos, PnL y tickets pendientes. Solo lectura.",
     S(), {"readOnlyHint": True}),
    ("analyze", "Corre la estrategia sobre las velas CERRADAS de un par (o de toda la whitelist) y dice si hay señal de entrada/salida y qué bloqueos de riesgo aplican. Solo lectura.",
     S(pair=STR), {"readOnlyHint": True}),
    ("backtest", "Backtest de la estrategia sobre N días de historia de Binance para un par (por defecto 730). "
     "Opcional: scenario (ver herramienta scenarios). Incluye validación fuera de muestra (mitad final) y "
     "rango Monte Carlo para el próximo año. Solo lectura.",
     dict(S(pair=STR, days=NUM, scenario=STR), required=["pair"]), {"readOnlyHint": True}),
    ("scenarios", "Lista los escenarios de estrategia guardados y su validación histórica. Solo lectura.",
     S(), {"readOnlyHint": True}),
    ("sync_stops", "Revisa si algún stop-loss se ejecutó en Binance y actualiza el registro.",
     S(), {"readOnlyHint": False}),
    ("propose_entry", "Prepara un ticket de COMPRA (no ejecuta nada). Muestre el ticket completo al usuario y pídale que escriba 'SI <ticket>'.",
     dict(S(pair=STR, stake_usdt=NUM, reason=STR), required=["pair"]), {"readOnlyHint": False}),
    ("propose_exit", "Prepara un ticket de VENTA de una operación abierta (no ejecuta nada).",
     dict(S(trade_id=STR, reason=STR), required=["trade_id"]), {"readOnlyHint": False}),
    ("execute_ticket", "EJECUTA una orden real en el exchange. Llamar SOLO con el texto que el usuario escribió literalmente ('SI T0007'). Nunca inventar ni completar la confirmación.",
     dict(S(ticket_id=STR, user_confirmation=STR), required=["ticket_id", "user_confirmation"]),
     {"readOnlyHint": False, "destructiveHint": True}),
    ("cancel_ticket", "Cancela un ticket pendiente.", dict(S(ticket_id=STR), required=["ticket_id"]),
     {"readOnlyHint": False}),
    ("halt", "Kill switch: bloquea toda nueva entrada. Úsalo ante cualquier duda.", S(reason=STR),
     {"readOnlyHint": False}),
    ("resume", "Quita el kill switch. Requiere que el usuario escriba 'REANUDAR'.",
     dict(S(user_confirmation=STR), required=["user_confirmation"]), {"readOnlyHint": False}),
]

_engine = None


def run_backtest(ex, cfg, pair, days, now, scenario=None):
    tf_ms = config.TIMEFRAMES[cfg["timeframe"]] * 60000
    warm_days = -(-strategy.min_candles(cfg["strategy"]) * tf_ms // 86400000)
    c = backtest.download(ex, pair, cfg["timeframe"], days + warm_days, now)
    start = now - days * 86400000
    rep = backtest.run(c, cfg, start_ms=start)
    out = dict(backtest.public(rep), pair=pair, dias=days, timeframe=cfg["timeframe"],
               escenario=scenario or cfg.get("_scenario") or "config.json")
    out["validacion_fuera_de_muestra"] = backtest.walk_forward(c, cfg, start + (now - start) // 2)
    if rep["operaciones"] >= 20:
        out["montecarlo_proximo_anio"] = backtest.montecarlo(
            rep["_trades"], float(cfg["stake_amount"]), max(1, int(rep["operaciones_por_anio"])))
    return out


def engine():
    global _engine
    if _engine is None:
        _engine = Engine(config.load())
    return _engine


def call(name, a):
    e = engine()
    if name == "status":
        return e.status()
    if name == "analyze":
        return e.analyze(a.get("pair"))
    if name == "backtest":
        days = int(a.get("days") or 730)
        if not 30 <= days <= 1825:
            raise EngineError("days entre 30 y 1825")
        if a["pair"] not in e.cfg["pair_whitelist"]:
            raise EngineError("Par fuera de la whitelist")
        cfg = e.cfg
        if a.get("scenario"):
            try:
                cfg = scenarios.apply(e.cfg, a["scenario"])
            except (ValueError, config.ConfigError) as err:
                raise EngineError(str(err))
        return run_backtest(e.ex, cfg, a["pair"], days, now_ms(), a.get("scenario"))
    if name == "scenarios":
        return {"escenarios": scenarios.summary(),
                "nota": "Resultados históricos, no garantía. Use backtest con scenario=<nombre> para revisarlos."}
    if name == "sync_stops":
        return e.sync_stops()
    if name == "propose_entry":
        return e.propose_entry(a["pair"], a.get("stake_usdt"), a.get("reason", ""))
    if name == "propose_exit":
        return e.propose_exit(a["trade_id"], a.get("reason", ""))
    if name == "execute_ticket":
        return e.execute_ticket(a["ticket_id"], a["user_confirmation"])
    if name == "cancel_ticket":
        return e.cancel_ticket(a["ticket_id"])
    if name == "halt":
        return e.halt(a.get("reason", "manual"))
    if name == "resume":
        return e.resume(a["user_confirmation"])
    raise EngineError("Herramienta desconocida: %s" % name)


def handle(msg):
    mid, method = msg.get("id"), msg.get("method")
    if mid is None:  # notificación
        return None
    if method == "initialize":
        res = {"protocolVersion": msg.get("params", {}).get("protocolVersion", PROTOCOL),
               "capabilities": {"tools": {}},
               "serverInfo": {"name": "binance-semiauto", "version": "1.0.0"}}
    elif method == "ping":
        res = {}
    elif method == "tools/list":
        res = {"tools": [{"name": n, "description": d, "inputSchema": s, "annotations": an}
                         for n, d, s, an in TOOLS]}
    elif method == "tools/call":
        p = msg.get("params", {})
        try:
            out = call(p.get("name"), p.get("arguments") or {})
            res = {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=1)}]}
        except (EngineError, ExchangeError, config.ConfigError, KeyError) as ex:
            res = {"content": [{"type": "text", "text": "ERROR: %s" % ex}], "isError": True}
        except Exception:  # nunca tumbar el servidor
            traceback.print_exc(file=sys.stderr)
            res = {"content": [{"type": "text", "text": "ERROR interno (ver stderr)"}], "isError": True}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Método no soportado"}}
    return {"jsonrpc": "2.0", "id": mid, "result": res}


def serve():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            reply = handle(json.loads(line))
        except ValueError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON inválido"}}
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    serve()
