"""Prueba de punta a punta del servidor MCP.

Arranca `server.py` como subproceso (igual que Claude Desktop / Claude Code), le habla JSON-RPC
por stdio y lo conecta a un Binance FALSO local (http://127.0.0.1) mediante BSA_BASE_URL.
Nunca toca Binance real ni usa claves reales: las claves son textos de prueba y el mock
verifica la firma HMAC de cada petición firmada.

Cubre: protocolo MCP, dry_run completo, testnet con órdenes firmadas + stop en el exchange +
stop ejecutado detectado por sync_stops, y live negándose a operar con una clave insegura.
"""
import hashlib
import hmac
import json
import math
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
H = 3600 * 1000
KEY, SECRET = "e2e-fake-key", "e2e-fake-secret"


def make_candles(n=400, seed=7):
    """Velas de 1h que terminan en la hora actual (la última sigue abierta)."""
    now = int(time.time() * 1000)
    start = now - now % H - (n - 1) * H
    rnd, p, out = random.Random(seed), 100.0, []
    for i in range(n):
        o = p
        p = max(1.0, p * (1 + 0.004 * math.sin(i / 40) + rnd.gauss(0, 0.006)))
        out.append([start + i * H, str(o), str(max(o, p) * 1.003), str(min(o, p) * 0.997), str(p),
                    str(100 + rnd.random() * 250), start + (i + 1) * H - 1])
    return out


class MockBinance:
    """Subconjunto de la API spot de Binance, con estado, suficiente para el flujo completo."""

    def __init__(self, restrictions=None):
        self.candles = make_candles()
        self.px = float(self.candles[-1][4])
        self.orders = {}
        self.log = []
        self.drop_posts = False
        self.restrictions = restrictions or {
            "ipRestrict": True, "enableReading": True, "enableSpotAndMarginTrading": True,
            "enableWithdrawals": False, "enableMargin": False, "enableFutures": False,
            "permitsUniversalTransfer": False, "enableInternalTransfer": False}
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _go(self, method):
                u = urllib.parse.urlsplit(self.path)
                if method == "POST" and mock.drop_posts:
                    self.close_connection = True  # simula caída de red: sin respuesta
                    return
                status, body = mock.route(method, u.path, u.query, self.headers)
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._go("GET")

            def do_POST(self):
                self._go("POST")

            def do_DELETE(self):
                self._go("DELETE")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    # ---------------- enrutado ----------------
    def route(self, method, path, query, headers):
        q = dict(urllib.parse.parse_qsl(query))
        self.log.append((method, path, q))
        if "signature" in q:
            unsigned = query.rsplit("&signature=", 1)[0]
            good = hmac.new(SECRET.encode(), unsigned.encode(), hashlib.sha256).hexdigest()
            if headers.get("X-MBX-APIKEY") != KEY or q["signature"] != good:
                return 401, {"code": -2014, "msg": "API-key format invalid."}
        if path == "/api/v3/time":
            return 200, {"serverTime": int(time.time() * 1000)}
        if path == "/api/v3/klines":
            lim = int(q.get("limit", 500))
            rows = self.candles
            if "startTime" in q:
                rows = [c for c in rows if c[0] >= int(q["startTime"])]
            return 200, rows[:lim] if "startTime" in q else rows[-lim:]
        if path == "/api/v3/ticker/price":
            return 200, {"symbol": q["symbol"], "price": "%.8f" % self.px}
        if path == "/api/v3/exchangeInfo":
            s = q["symbol"]
            return 200, {"symbols": [{
                "symbol": s, "status": "TRADING", "baseAsset": s[:-4], "quoteAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.01000000"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.00001000", "minQty": "0.00001000"},
                    {"filterType": "NOTIONAL", "minNotional": "5.00000000"}]}]}
        if "signature" not in q:
            return 401, {"code": -1102, "msg": "Mandatory parameter 'signature' was not sent."}
        if path == "/sapi/v1/account/apiRestrictions":
            return 200, self.restrictions
        if path == "/api/v3/account":
            return 200, {"balances": [{"asset": "USDT", "free": "10000.0", "locked": "0"},
                                      {"asset": "BTC", "free": "1.0", "locked": "0"}]}
        if path == "/api/v3/order":
            return self.order(method, q)
        return 404, {"msg": "ruta no simulada: " + path}

    def order(self, method, q):
        cid = q.get("newClientOrderId") or q.get("origClientOrderId")
        if method == "GET":
            o = self.orders.get(cid)
            return (200, o) if o else (400, {"code": -2013, "msg": "Order does not exist."})
        if method == "DELETE":
            o = self.orders.get(cid)
            if not o or o["status"] != "NEW":
                return 400, {"code": -2011, "msg": "Unknown order sent."}
            o["status"] = "CANCELED"
            return 200, o
        if q["type"] == "MARKET":
            if q["side"] == "BUY":
                quote = float(q["quoteOrderQty"])
                qty = quote / self.px
            else:
                qty = float(q["quantity"])
                quote = qty * self.px
            fee = qty * 0.001 if q["side"] == "BUY" else quote * 0.001
            o = {"symbol": q["symbol"], "clientOrderId": cid, "side": q["side"], "type": "MARKET",
                 "status": "FILLED", "executedQty": "%.8f" % qty, "cummulativeQuoteQty": "%.8f" % quote,
                 "fills": [{"price": "%.8f" % self.px, "qty": "%.8f" % qty, "commission": "%.8f" % fee,
                            "commissionAsset": q["symbol"][:-4] if q["side"] == "BUY" else "USDT"}]}
        elif q["type"] == "STOP_LOSS_LIMIT":
            assert float(q["price"]) < float(q["stopPrice"]), "límite debe ir bajo el stop"
            o = {"symbol": q["symbol"], "clientOrderId": cid, "side": "SELL", "type": q["type"],
                 "status": "NEW", "origQty": q["quantity"], "stopPrice": q["stopPrice"],
                 "price": q["price"], "executedQty": "0", "cummulativeQuoteQty": "0"}
        else:
            return 400, {"msg": "tipo no simulado"}
        self.orders[cid] = o
        return 200, o

    def fill_stop(self, cid):
        o = self.orders[cid]
        o.update(status="FILLED", executedQty=o["origQty"],
                 cummulativeQuoteQty="%.8f" % (float(o["origQty"]) * float(o["price"])))

    def posted(self, otype):
        return [q for m, p, q in self.log if m == "POST" and p == "/api/v3/order" and q["type"] == otype]


class McpClient:
    """Cliente MCP mínimo por stdio, como lo haría Claude."""

    def __init__(self, env):
        self.p = subprocess.Popen([sys.executable, os.path.join(ROOT, "server.py")], env=env,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, encoding="utf-8")
        self.n = 0

    def raw(self, line):
        self.p.stdin.write(line + "\n")
        self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def rpc(self, method, params=None, notify=False):
        msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if notify:
            self.p.stdin.write(json.dumps(msg) + "\n")
            self.p.stdin.flush()
            return None
        self.n += 1
        msg["id"] = self.n
        r = self.raw(json.dumps(msg))
        assert r["id"] == self.n, r
        return r

    def tool(self, name, **args):
        r = self.rpc("tools/call", {"name": name, "arguments": args})["result"]
        text = r["content"][0]["text"]
        if r.get("isError"):
            return None, text
        return json.loads(text), None

    def close(self):
        self.p.stdin.close()
        self.p.wait(timeout=10)
        err = self.p.stderr.read()
        self.p.stderr.close()
        self.p.stdout.close()
        return err


class E2EBase(unittest.TestCase):
    mode = "dry_run"
    restrictions = None
    cfg_over = {}

    def setUp(self):
        self.mock = MockBinance(self.restrictions)
        self.tmp = tempfile.mkdtemp()
        with open(os.path.join(ROOT, "config.example.json"), encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg.update(mode=self.mode, live_confirmed=self.mode == "live", **self.cfg_over)
        path = os.path.join(self.tmp, "config.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
        env.update(BSA_CONFIG=path, BSA_STATE_DIR=os.path.join(self.tmp, "state"),
                   BSA_BASE_URL=self.mock.url, NO_PROXY="127.0.0.1,localhost",
                   BINANCE_API_KEY=KEY, BINANCE_API_SECRET=SECRET, PYTHONIOENCODING="utf-8")
        self.c = McpClient(env)
        init = self.c.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                         "clientInfo": {"name": "e2e", "version": "1"}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "binance-semiauto")
        self.c.rpc("notifications/initialized", notify=True)

    def tearDown(self):
        self.stderr = self.c.close()
        self.mock.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def audit(self):
        with open(os.path.join(self.tmp, "state", "audit-%s.jsonl" % self.mode), encoding="utf-8") as fh:
            return [json.loads(x)["event"] for x in fh]

    def ok(self, name, **args):
        out, err = self.c.tool(name, **args)
        self.assertIsNone(err, "%s falló: %s" % (name, err))
        return out


class TestProtocol(E2EBase):
    def test_handshake_and_tools(self):
        tools = {t["name"]: t for t in self.c.rpc("tools/list")["result"]["tools"]}
        self.assertEqual(set(tools), {"status", "analyze", "backtest", "scenarios", "sync_stops", "propose_entry",
                                      "propose_exit", "execute_ticket", "cancel_ticket", "halt", "resume"})
        self.assertTrue(tools["execute_ticket"]["annotations"]["destructiveHint"])
        self.assertTrue(tools["status"]["annotations"]["readOnlyHint"])
        self.assertEqual(self.c.rpc("ping")["result"], {})
        self.assertEqual(self.c.rpc("resources/list")["error"]["code"], -32601)
        self.assertEqual(self.c.raw("{no es json")["error"]["code"], -32700)
        _, err = self.c.tool("no_existe")
        self.assertIn("desconocida", err)
        # El servidor sigue vivo después de los errores
        self.assertEqual(self.ok("status")["mode"], "dry_run")


class TestDryRunE2E(E2EBase):
    def test_full_session(self):
        st = self.ok("status")
        self.assertEqual(st["capital_disponible_USDT"], 1000)
        self.assertEqual(st["warning"], "sin dinero real")

        an = self.ok("analyze")
        self.assertEqual([a["pair"] for a in an], ["BTCUSDT", "ETHUSDT", "SOLUSDT"])
        self.assertIn("entry_signal", an[0])
        # La vela en curso (abierta) no se usa
        self.assertLess(time.strptime(an[0]["vela_cerrada"], "%Y-%m-%d %H:%M:%S UTC"), time.gmtime())

        bt = self.ok("backtest", pair="BTCUSDT", days=30)
        self.assertIn("comprar_y_mantener_pct", bt)
        _, err = self.c.tool("backtest", pair="DOGEUSDT")
        self.assertIn("whitelist", err)

        tk = self.ok("propose_entry", pair="BTCUSDT", stake_usdt=20, reason="e2e")
        tid = tk["id"]
        self.assertEqual(tk["confirmar_escribiendo"], "SI %s" % tid)
        for bad in ("si", "dale", "SI a todo", "SI T9999"):
            _, err = self.c.tool("execute_ticket", ticket_id=tid, user_confirmation=bad)
            self.assertIn("Confirmación no válida", err)
        res = self.ok("execute_ticket", ticket_id=tid, user_confirmation="SI %s" % tid)
        trade_id = res["trade"]["id"]
        _, err = self.c.tool("execute_ticket", ticket_id=tid, user_confirmation="SI %s" % tid)
        self.assertIn("ya está executed", err)

        st = self.ok("status")
        self.assertAlmostEqual(st["capital_disponible_USDT"], 980, places=2)
        self.assertEqual(len(st["operaciones_abiertas"]), 1)

        # Límites duros: monto, duplicado, whitelist
        _, err = self.c.tool("propose_entry", pair="ETHUSDT", stake_usdt=500)
        self.assertIn("max_order_usdt", err)
        _, err = self.c.tool("propose_entry", pair="BTCUSDT")
        self.assertIn("Ya hay una operación abierta", err)
        _, err = self.c.tool("propose_entry", pair="XRPUSDT")
        self.assertIn("pair_whitelist", err)

        # Cancelar un ticket
        tk2 = self.ok("propose_entry", pair="ETHUSDT")
        self.ok("cancel_ticket", ticket_id=tk2["id"])
        _, err = self.c.tool("execute_ticket", ticket_id=tk2["id"], user_confirmation="SI %s" % tk2["id"])
        self.assertIn("ya está cancelled", err)

        # Salida
        ex = self.ok("propose_exit", trade_id=trade_id, reason="e2e")
        closed = self.ok("execute_ticket", ticket_id=ex["id"], user_confirmation="sí %s" % ex["id"])
        self.assertEqual(closed["trade"]["status"], "closed")
        st = self.ok("status")
        self.assertEqual(st["operaciones_cerradas"], 1)
        self.assertLess(st["pnl_total"], 0)  # solo comisiones y slippage: precio sin cambio

        # Kill switch
        self.ok("halt", reason="prueba")
        _, err = self.c.tool("propose_entry", pair="SOLUSDT")
        self.assertIn("Kill switch", err)
        _, err = self.c.tool("resume", user_confirmation="ok")
        self.assertIn("REANUDAR", err)
        self.ok("resume", user_confirmation="REANUDAR")
        self.ok("propose_entry", pair="SOLUSDT")

        # dry_run nunca firma peticiones ni envía órdenes al exchange
        self.assertFalse([q for m, p, q in self.mock.log if "signature" in q])
        self.assertIn("confirm_rejected", self.audit())

    def test_price_drift_kills_ticket(self):
        tk = self.ok("propose_entry", pair="BTCUSDT")
        self.mock.px *= 1.02
        _, err = self.c.tool("execute_ticket", ticket_id=tk["id"], user_confirmation="SI %s" % tk["id"])
        self.assertIn("precio se movió", err)
        self.assertEqual(self.ok("status")["operaciones_abiertas"], [])


class TestTestnetE2E(E2EBase):
    mode = "testnet"

    def test_orders_stop_and_sync(self):
        self.assertEqual(self.ok("status")["capital_disponible_USDT"], 10000)
        tk = self.ok("propose_entry", pair="BTCUSDT", stake_usdt=20)
        res = self.ok("execute_ticket", ticket_id=tk["id"], user_confirmation="SI %s" % tk["id"])
        tr = res["trade"]
        self.assertIsNone(res["kill_switch"])
        self.assertEqual(tr["stop_order"], "bsa-%s-sl" % tr["id"])

        buys, stops = self.mock.posted("MARKET"), self.mock.posted("STOP_LOSS_LIMIT")
        self.assertEqual(buys[0]["quoteOrderQty"], "20.00")
        self.assertEqual(buys[0]["newClientOrderId"], "bsa-%s" % tk["id"])
        self.assertEqual(len(stops), 1)
        # Cantidad del stop = comprado - comisión, redondeada a LOT_SIZE
        self.assertLessEqual(float(stops[0]["quantity"]), tr["qty"])
        self.assertAlmostEqual(float(stops[0]["stopPrice"]), self.mock.px * 0.97, delta=0.02)

        # Sin cambios: sync_stops no cierra nada
        self.assertEqual(self.ok("sync_stops"), [])
        # El stop se ejecuta en Binance mientras el usuario no está
        self.mock.fill_stop(tr["stop_order"])
        changed = self.ok("sync_stops")
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0]["trade"]["exit_reason"], "stoploss (exchange)")
        st = self.ok("status")
        self.assertEqual(st["operaciones_abiertas"], [])
        self.assertLess(st["pnl_total"], 0)

    def test_manual_exit_cancels_stop_first(self):
        tk = self.ok("propose_entry", pair="ETHUSDT")
        tr = self.ok("execute_ticket", ticket_id=tk["id"], user_confirmation="SI %s" % tk["id"])["trade"]
        ex = self.ok("propose_exit", trade_id=tr["id"])
        out = self.ok("execute_ticket", ticket_id=ex["id"], user_confirmation="SI %s" % ex["id"])
        self.assertEqual(out["trade"]["status"], "closed")
        self.assertEqual(self.mock.orders[tr["stop_order"]]["status"], "CANCELED")
        self.assertEqual(self.mock.posted("MARKET")[-1]["side"], "SELL")

    def test_exit_after_stop_filled_does_not_sell_twice(self):
        tk = self.ok("propose_entry", pair="SOLUSDT")
        tr = self.ok("execute_ticket", ticket_id=tk["id"], user_confirmation="SI %s" % tk["id"])["trade"]
        ex = self.ok("propose_exit", trade_id=tr["id"])
        self.mock.fill_stop(tr["stop_order"])
        out = self.ok("execute_ticket", ticket_id=ex["id"], user_confirmation="SI %s" % ex["id"])
        self.assertEqual(out["trade"]["exit_reason"], "stoploss (exchange)")
        self.assertEqual([q["side"] for q in self.mock.posted("MARKET")], ["BUY"])

    def test_no_response_halts_and_never_retries(self):
        tk = self.ok("propose_entry", pair="BTCUSDT")
        self.mock.drop_posts = True
        _, err = self.c.tool("execute_ticket", ticket_id=tk["id"], user_confirmation="SI %s" % tk["id"])
        self.assertIn("Puede haberse ejecutado", err)
        self.mock.drop_posts = False
        st = self.ok("status")
        self.assertIn("sin respuesta", st["kill_switch"])
        _, err = self.c.tool("execute_ticket", ticket_id=tk["id"], user_confirmation="SI %s" % tk["id"])
        self.assertIn("ya está unknown", err)
        _, err = self.c.tool("propose_entry", pair="ETHUSDT")
        self.assertIn("Kill switch", err)


class TestLiveUnsafeKeyE2E(E2EBase):
    mode = "live"
    restrictions = {"ipRestrict": True, "enableSpotAndMarginTrading": True, "enableWithdrawals": True}

    def test_refuses_to_trade(self):
        self.assertEqual(self.ok("status")["warning"], "DINERO REAL")
        _, err = self.c.tool("propose_entry", pair="BTCUSDT")
        self.assertIn("Clave API insegura", err)
        self.assertIn("enableWithdrawals", err)
        _, err = self.c.tool("analyze")
        self.assertIn("Clave API insegura", err)
        self.assertEqual(self.mock.posted("MARKET"), [])


class TestLiveNoIpE2E(E2EBase):
    mode = "live"
    restrictions = {"ipRestrict": False, "enableSpotAndMarginTrading": True}

    def test_refuses_without_ip_whitelist(self):
        _, err = self.c.tool("propose_entry", pair="BTCUSDT")
        self.assertIn("ipRestrict", err)


if __name__ == "__main__":
    unittest.main()
