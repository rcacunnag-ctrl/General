import copy
import json
import math
import os
import random
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from bsa import backtest, config, risk, strategy  # noqa: E402
from bsa.engine import Engine, EngineError  # noqa: E402
from bsa.exchange import Binance, ExchangeError, floor_step, sign  # noqa: E402
import server  # noqa: E402

H = 3600 * 1000
T0 = 1_760_000_000_000 - (1_760_000_000_000 % H)


def make_candles(n=400, seed=1, start=T0, drift=0.0):
    rnd, p, out = random.Random(seed), 100.0, []
    for i in range(n):
        o = p
        p = max(1.0, p * (1 + drift + 0.004 * math.sin(i / 40) + rnd.gauss(0, 0.006)))
        out.append({"t": start + i * H, "o": o, "h": max(o, p) * 1.003, "l": min(o, p) * 0.997,
                    "c": p, "v": 100 + rnd.random() * 100 + rnd.random() * 150,
                    "close_t": start + (i + 1) * H - 1})
    return out


def cfg_base(tmp, **over):
    with open(os.path.join(ROOT, "config.example.json")) as fh:
        c = json.load(fh)
    c.update(over)
    config.validate(c)
    c["_state_dir"] = tmp
    return c


class FakeEx:
    def __init__(self, candles, price=None):
        self.candles, self._price, self.calls = candles, price, []

    def klines(self, symbol, interval, limit=500, start_ms=None):
        return self.candles[-limit:]

    def price(self, symbol):
        return self._price if self._price is not None else self.candles[-1]["c"]

    def filters(self, symbol):
        return {"step": "0.00001", "min_qty": 0.00001, "tick": "0.01", "min_notional": 5.0,
                "base": symbol[:-4], "quote": "USDT"}

    def sync_time(self):
        self.calls.append("sync")


class TestSigning(unittest.TestCase):
    def test_binance_doc_vector(self):
        # Ejemplo oficial de la documentación de Binance (HMAC SHA256)
        secret = "NhqPtmdSJYdKjVHjA7PZj4Mge3R5YNiP1e3UZjInClVN65XAbvqqM6A7H5fATj0j"
        q = ("symbol=LTCBTC&side=BUY&type=LIMIT&timeInForce=GTC&quantity=1&price=0.1"
             "&recvWindow=5000&timestamp=1499827319559")
        self.assertEqual(sign(secret, q),
                         "c8db56825ae71d6d79447849e617115f4a920fa2acdcab2b053c4b2838bd6b71")

    def test_floor_step(self):
        self.assertEqual(str(floor_step(0.123456789, "0.00001")), "0.12345")

    def test_keys_never_required_for_public(self):
        seen = []
        ex = Binance("dry_run", http=lambda m, u, h: (seen.append((u, h)) or (200, '{"price":"1"}')))
        ex.price("BTCUSDT")
        self.assertNotIn("X-MBX-APIKEY", seen[0][1])

    def test_unsafe_key_refused(self):
        body = json.dumps({"enableWithdrawals": True, "ipRestrict": True, "enableSpotAndMarginTrading": True})
        ex = Binance("live", http=lambda m, u, h: (200, body))
        ex.key, ex.secret = "k", "s"
        with self.assertRaisesRegex(ExchangeError, "enableWithdrawals"):
            ex.check_key_restrictions()

    def test_no_ip_whitelist_refused(self):
        body = json.dumps({"ipRestrict": False, "enableSpotAndMarginTrading": True})
        ex = Binance("live", http=lambda m, u, h: (200, body))
        ex.key, ex.secret = "k", "s"
        with self.assertRaisesRegex(ExchangeError, "ipRestrict"):
            ex.check_key_restrictions()


class TestConfig(unittest.TestCase):
    def test_live_requires_confirmation(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(config.ConfigError):
                cfg_base(d, mode="live")

    def test_stoploss_mandatory(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(config.ConfigError):
                cfg_base(d, stoploss=0)


class TestStrategy(unittest.TestCase):
    def test_no_lookahead_open_candle_dropped(self):
        c = make_candles(10)
        self.assertEqual(len(strategy.closed_only(c, c[-1]["close_t"])), 9)

    def test_signals_exist(self):
        rows = strategy.populate(make_candles(600), cfg_base(tempfile.mkdtemp())["strategy"])
        self.assertTrue(any(r["enter"] for r in rows))
        self.assertTrue(any(r["exit"] for r in rows))

    def test_rsi_bounds(self):
        r = strategy.rsi([c["c"] for c in make_candles(200)], 14)
        self.assertTrue(all(0 <= x <= 100 for x in r if x is not None))


class TestBacktest(unittest.TestCase):
    def test_runs_and_reports(self):
        cfg = cfg_base(tempfile.mkdtemp())
        rep = backtest.run(make_candles(1500, seed=3), cfg)
        self.assertGreater(rep["operaciones"], 0)
        self.assertIn("comprar_y_mantener_pct", rep)
        self.assertGreaterEqual(rep["max_drawdown_usdt"], 0)

    def test_stoploss_respected(self):
        cfg = cfg_base(tempfile.mkdtemp())
        rep = backtest.run(make_candles(1500, seed=5), cfg)
        worst = -cfg["stoploss"] * 100 + 2 * (cfg["fee"] + cfg["slippage"]) * 100 + 0.01
        for t in rep["ultimas_operaciones"]:
            if t["reason"] == "stoploss":
                self.assertGreaterEqual(t["pct"], -worst - 3)  # gap a la apertura permitido


class TestBacktestV2(unittest.TestCase):
    def test_mtm_drawdown_not_below_closed(self):
        cfg = cfg_base(tempfile.mkdtemp())
        rep = backtest.run(make_candles(1500, seed=3), cfg)
        eq = peak = dd = 0.0
        for t in rep["_trades"]:
            eq += t["pnl"]
            peak = max(peak, eq)
            dd = max(dd, peak - eq)
        self.assertGreaterEqual(rep["max_drawdown_usdt"], round(dd, 2))
        self.assertIn("max_drawdown_pct_capital", rep)
        self.assertNotIn("_trades", backtest.public(rep))

    def test_roi_breakeven_is_labeled(self):
        cfg = cfg_base(tempfile.mkdtemp())
        rep = backtest.run(make_candles(3000, seed=4), cfg)
        for t in rep["_trades"]:
            if t["reason"] == "roi":
                self.assertGreater(t["pnl"], 0)

    def test_protections_reduce_trades(self):
        tmp = tempfile.mkdtemp()
        c = make_candles(3000, seed=2)
        loose = backtest.run(c, cfg_base(tmp), protections=False)
        strict = cfg_base(tmp, dry_run_wallet=20)
        strict["protections"] = dict(strict["protections"], max_orders_per_day=2,
                                     max_daily_loss_usdt=0.1)
        tight = backtest.run(c, strict)
        self.assertLessEqual(tight["operaciones"], loose["operaciones"])

    def test_window_and_walk_forward(self):
        cfg = cfg_base(tempfile.mkdtemp())
        c = make_candles(3000, seed=6)
        split = c[1800]["t"]
        a = backtest.run(c, cfg, end_ms=split)
        b = backtest.run(c, cfg, start_ms=split)
        self.assertTrue(all(t["open_t"] < split for t in a["_trades"]))
        self.assertTrue(all(t["open_t"] >= split for t in b["_trades"]))
        wf = backtest.walk_forward(c, cfg, split)
        self.assertIn("robusto", wf)

    def test_montecarlo_percentiles_ordered(self):
        trades = [{"pnl": x} for x in (1, -0.5, 0.8, -0.6, 0.2, -0.1)]
        mc = backtest.montecarlo(trades, 20, 50, sims=300)
        p = mc["pnl_pct_stake"]
        self.assertTrue(p["p5"] <= p["p50"] <= p["p95"])
        self.assertTrue(0 <= mc["prob_perdida_pct"] <= 100)

    def test_trend_filter_only_removes_entries(self):
        base = cfg_base(tempfile.mkdtemp())["strategy"]
        c = make_candles(1500, seed=8)
        plain = strategy.populate(c, base)
        filt = strategy.populate(c, dict(base, trend_ema=100))
        for a, b in zip(plain, filt):
            if b["enter"]:
                self.assertTrue(a["enter"])
                self.assertGreater(b["c"], b["trend"])

    def test_no_exit_signal_flag(self):
        base = cfg_base(tempfile.mkdtemp())["strategy"]
        rows = strategy.populate(make_candles(800), dict(base, use_exit_signal=False))
        self.assertFalse(any(r["exit"] for r in rows))


class TestScenarios(unittest.TestCase):
    def test_all_scenarios_apply_and_validate(self):
        from bsa import scenarios
        cfg = cfg_base(tempfile.mkdtemp())
        for n in scenarios.names():
            out = scenarios.apply(cfg, n)
            self.assertIn(out["timeframe"], config.TIMEFRAMES)
            self.assertEqual(cfg["mode"], out["mode"])  # nunca cambia el modo ni los límites
            self.assertEqual(cfg["max_order_usdt"], out["max_order_usdt"])


class EngineCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = cfg_base(self.tmp)
        self.candles = make_candles(400)
        self.now = self.candles[-1]["close_t"] + 1000
        self.ex = FakeEx(self.candles)
        self.e = Engine(self.cfg, exchange=self.ex, clock=lambda: self.now)


class TestApprovalGate(EngineCase):
    def test_full_cycle_dry_run(self):
        tk = self.e.propose_entry("BTCUSDT", 20, "prueba")
        self.assertEqual(tk["confirmar_escribiendo"], "SI %s" % tk["id"])
        self.assertEqual(self.e.ledger.open_trades(), [])  # proponer no ejecuta
        r = self.e.execute_ticket(tk["id"], "sí %s" % tk["id"])
        tr = r["trade"]
        self.assertEqual(tr["status"], "open")
        self.assertAlmostEqual(self.e.ledger.s["wallet"]["USDT"], 980.0)
        self.ex._price = tr["open_rate"] * 1.02
        ex_tk = self.e.propose_exit(tr["id"], "toma de ganancia")
        r2 = self.e.execute_ticket(ex_tk["id"], "SI " + ex_tk["id"])
        self.assertGreater(r2["trade"]["profit_abs"], 0)
        with open(self.e.ledger.audit_path) as fh:
            events = [json.loads(l)["event"] for l in fh]
        self.assertIn("ticket_approved", events)
        self.assertIn("order_executed", events)

    def test_generic_yes_rejected(self):
        tk = self.e.propose_entry("BTCUSDT")
        for bad in ("si", "yes", "ok dale", "SI T9999", "yes to all", ""):
            with self.assertRaises(EngineError):
                self.e.execute_ticket(tk["id"], bad)
        self.assertEqual(self.e.ledger.open_trades(), [])

    def test_ticket_single_use(self):
        tk = self.e.propose_entry("BTCUSDT")
        self.e.execute_ticket(tk["id"], "SI " + tk["id"])
        with self.assertRaisesRegex(EngineError, "ya está"):
            self.e.execute_ticket(tk["id"], "SI " + tk["id"])

    def test_ticket_expires(self):
        tk = self.e.propose_entry("BTCUSDT")
        self.now += 121_000
        with self.assertRaisesRegex(EngineError, "expiró"):
            self.e.execute_ticket(tk["id"], "SI " + tk["id"])

    def test_price_drift_invalidates(self):
        tk = self.e.propose_entry("BTCUSDT")
        self.ex._price = self.candles[-1]["c"] * 1.01
        with self.assertRaisesRegex(EngineError, "precio se movió"):
            self.e.execute_ticket(tk["id"], "SI " + tk["id"])


class TestRiskLimits(EngineCase):
    def test_whitelist(self):
        with self.assertRaisesRegex(EngineError, "whitelist"):
            self.e.propose_entry("DOGEUSDT")

    def test_max_order(self):
        with self.assertRaisesRegex(EngineError, "max_order_usdt"):
            self.e.propose_entry("BTCUSDT", 500)

    def test_max_open_trades_and_duplicate(self):
        for p in ("BTCUSDT", "ETHUSDT"):
            tk = self.e.propose_entry(p)
            self.e.execute_ticket(tk["id"], "SI " + tk["id"])
        with self.assertRaisesRegex(EngineError, "max_open_trades"):
            self.e.propose_entry("SOLUSDT")
        with self.assertRaisesRegex(EngineError, "Ya hay"):
            self.e.propose_entry("BTCUSDT")

    def test_daily_loss_and_stoploss_guard(self):
        for _ in range(2):
            self.ex._price = None
            tk = self.e.propose_entry("BTCUSDT")
            tr = self.e.execute_ticket(tk["id"], "SI " + tk["id"])["trade"]
            self.ex._price = tr["open_rate"] * 0.95
            self.e.sync_stops()
            self.now += 3 * H  # pasa el cooldown
        self.ex._price = None
        with self.assertRaisesRegex(EngineError, "StoplossGuard"):
            self.e.propose_entry("ETHUSDT")

    def test_kill_switch(self):
        self.e.halt("prueba")
        with self.assertRaisesRegex(EngineError, "Kill switch"):
            self.e.propose_entry("BTCUSDT")
        with self.assertRaises(EngineError):
            self.e.resume("ok")
        self.e.resume("REANUDAR")
        self.e.propose_entry("BTCUSDT")

    def test_roi_table(self):
        self.assertEqual(risk.roi_target(self.cfg, 0), 0.04)
        self.assertEqual(risk.roi_target(self.cfg, 300), 0.02)
        self.assertEqual(risk.roi_target(self.cfg, 800), 0.0)


class TestMCP(EngineCase):
    def test_protocol(self):
        server._engine = self.e
        init = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "binance-semiauto")
        self.assertIsNone(server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        tools = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
        ex = [t for t in tools if t["name"] == "execute_ticket"][0]
        self.assertTrue(ex["annotations"]["destructiveHint"])
        r = server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                           "params": {"name": "execute_ticket",
                                      "arguments": {"ticket_id": "T0001", "user_confirmation": "si"}}})
        self.assertTrue(r["result"]["isError"])
        r = server.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                           "params": {"name": "status", "arguments": {}}})
        self.assertEqual(json.loads(r["result"]["content"][0]["text"])["mode"], "dry_run")
        server._engine = None

    def test_backtest_tool_with_scenario(self):
        from bsa import scenarios
        c = make_candles(2500, seed=3)
        ex = FakeEx(c)
        out = server.run_backtest(ex, self.cfg, "BTCUSDT", 60, c[-1]["close_t"] + 1)
        self.assertIn("validacion_fuera_de_muestra", out)
        self.assertNotIn("_trades", out)
        json.dumps(out)
        cfg = scenarios.apply(self.cfg, "a_cruce_lento_1h")
        out = server.run_backtest(ex, cfg, "BTCUSDT", 60, c[-1]["close_t"] + 1, "a_cruce_lento_1h")
        self.assertEqual(out["escenario"], "a_cruce_lento_1h")


if __name__ == "__main__":
    unittest.main()
