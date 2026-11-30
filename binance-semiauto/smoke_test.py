#!/usr/bin/env python3
"""Prueba de humo contra Binance REAL, solo lectura y sin claves.

Arranca server.py como lo haría Claude, en modo dry_run forzado y con un estado temporal,
y llama status, analyze y un backtest corto con datos públicos reales de Binance.
No envía órdenes, no firma peticiones y no toca su state/.

    py smoke_test.py            (Windows)
    python3 smoke_test.py       (macOS / Linux)
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.abspath(__file__))


def main():
    tmp = tempfile.mkdtemp(prefix="bsa-smoke-")
    src = os.path.join(ROOT, "config.json")
    if not os.path.exists(src):
        src = os.path.join(ROOT, "config.example.json")
    with open(src, encoding="utf-8") as fh:
        cfg = json.load(fh)
    cfg.update(mode="dry_run", live_confirmed=False)
    path = os.path.join(tmp, "config.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh)
    env = dict(os.environ, BSA_CONFIG=path, BSA_STATE_DIR=os.path.join(tmp, "state"),
               PYTHONIOENCODING="utf-8")
    for k in ("BINANCE_API_KEY", "BINANCE_API_SECRET", "BSA_BASE_URL"):
        env.pop(k, None)
    p = subprocess.Popen([sys.executable, os.path.join(ROOT, "server.py")], env=env, text=True,
                         encoding="utf-8", stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    n, ok = 0, True

    def rpc(method, params=None):
        nonlocal n
        n += 1
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": params or {}}) + "\n")
        p.stdin.flush()
        return json.loads(p.stdout.readline())

    try:
        info = rpc("initialize", {"protocolVersion": "2025-06-18"})["result"]["serverInfo"]
        print("Servidor MCP: %s %s" % (info["name"], info["version"]))
        print("Herramientas: %d" % len(rpc("tools/list")["result"]["tools"]))
        pair = cfg["pair_whitelist"][0]
        for name, args in (("status", {}), ("analyze", {}), ("backtest", {"pair": pair, "days": 30})):
            r = rpc("tools/call", {"name": name, "arguments": args})["result"]
            text = r["content"][0]["text"]
            if r.get("isError"):
                ok = False
                print("[FALLA] %s: %s" % (name, text))
                continue
            out = json.loads(text)
            if name == "status":
                print("[OK] status: modo %s, capital simulado %s USDT" % (out["mode"], out["capital_disponible_USDT"]))
            elif name == "analyze":
                for a in out:
                    print("[OK] analyze %s: cierre %s, RSI %s, señal entrada %s" % (
                        a["pair"], a.get("close"), a.get("rsi"), a.get("entry_signal")))
            else:
                print("[OK] backtest %s 30 días: %d operaciones, PnL %s USDT, comprar y mantener %s%%" % (
                    pair, out["operaciones"], out["pnl_total_usdt"], out["comprar_y_mantener_pct"]))
    finally:
        p.stdin.close()
        p.wait(timeout=10)
        shutil.rmtree(tmp, ignore_errors=True)
    print("\nRESULTADO: %s" % ("TODO OK, el servidor llega a Binance." if ok else
                               "Hay fallas. Revise la tabla de solución de problemas del README."))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
