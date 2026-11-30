"""Motor semi-automático: analiza, propone tickets y ejecuta SOLO con confirmación humana.

Flujo de una orden:
  propose_entry / propose_exit  -> ticket T0007 (expira en ticket_ttl_seconds)
  usuario escribe:  SI T0007
  execute_ticket(T0007, "SI T0007") -> revalida riesgo y precio -> orden -> stop en exchange
"""
import re

from . import risk, strategy
from .exchange import Binance, ExchangeError, NetworkError, fill_summary
from .ledger import Ledger, iso, now_ms


class EngineError(RuntimeError):
    pass


CONFIRM_RE = re.compile(r"^\s*(s[ií]|yes)\s+(T\d{4,})\s*$", re.IGNORECASE)


class Engine:
    def __init__(self, cfg, exchange=None, clock=now_ms):
        self.cfg = cfg
        self.mode = cfg["mode"]
        self.ex = exchange or Binance(self.mode)
        self.clock = clock
        self.ledger = Ledger(cfg["_state_dir"], self.mode, cfg.get("dry_run_wallet", 0))
        self._checked = False
        self._synced = False

    # ---------------- seguridad ----------------
    def _sync(self):
        # Evita "Timestamp for this request" si el reloj de Windows está desfasado.
        if not self._synced and self.mode in ("testnet", "live"):
            self.ex.sync_time()
            self._synced = True

    def preflight(self):
        if self._checked:
            return
        if self.mode in ("testnet", "live"):
            self._sync()
            if self.mode == "live":
                self.ex.check_key_restrictions()
        self._checked = True

    # ---------------- datos ----------------
    def _candles(self, pair):
        n = max(self.cfg.get("startup_candles", 200), strategy.min_candles(self.cfg["strategy"]))
        raw = self.ex.klines(pair, self.cfg["timeframe"], limit=min(n + 1, 1000))
        closed = strategy.closed_only(raw, self.clock())
        if len(closed) < strategy.min_candles(self.cfg["strategy"]):
            raise EngineError("Velas insuficientes para %s" % pair)
        return strategy.populate(closed, self.cfg["strategy"])

    def capital(self):
        q = self.cfg["quote"]
        if self.mode == "dry_run":
            return self.ledger.s["wallet"].get(q, 0.0)
        self._sync()
        return self.ex.free(q)

    # ---------------- herramientas de lectura ----------------
    def status(self):
        now = self.clock()
        L = self.ledger
        today = risk.day_start(now)
        closed = L.closed_trades()
        return {
            "mode": self.mode,
            "warning": "DINERO REAL" if self.mode == "live" else "sin dinero real",
            "capital_disponible_%s" % self.cfg["quote"]: round(self.capital(), 2),
            "wallet_simulada": L.s["wallet"] if self.mode == "dry_run" else None,
            "kill_switch": L.s.get("halted"),
            "operaciones_abiertas": L.open_trades(),
            "bloqueos_activos": risk.active_locks(L, now),
            "ordenes_hoy": "%d / %d" % (len(L.orders_since(today)),
                                        self.cfg["protections"]["max_orders_per_day"]),
            "pnl_hoy": round(sum(t["profit_abs"] for t in closed if t["close_ts"] >= today), 2),
            "pnl_total": round(sum(t["profit_abs"] for t in closed), 2),
            "operaciones_cerradas": len(closed),
            "tickets_pendientes": [t for t in L.s["tickets"].values()
                                   if t["state"] == "pending" and t["expires"] > now],
        }

    def analyze(self, pair=None):
        self.preflight()
        pairs = [pair] if pair else self.cfg["pair_whitelist"]
        out, now = [], self.clock()
        for p in pairs:
            if p not in self.cfg["pair_whitelist"]:
                out.append({"pair": p, "error": "no está en pair_whitelist"})
                continue
            rows = self._candles(p)
            last = rows[-1]
            item = {"pair": p, "vela_cerrada": iso(last["close_t"] + 1), **strategy.explain(last)}
            t = next((t for t in self.ledger.open_trades() if t["pair"] == p), None)
            if t:
                price = self.ex.price(p)
                item["operacion_abierta"] = {
                    "trade_id": t["id"], "entrada": t["open_rate"], "precio": price,
                    "pnl_pct": round((price / t["open_rate"] - 1) * 100, 2),
                    "salida_sugerida_por": risk.exit_reasons(self.cfg, t, price, last, now)}
            else:
                item["bloqueos_entrada"] = risk.entry_blockers(
                    self.ledger, self.cfg, p, self.cfg["stake_amount"], now, self.capital())
            out.append(item)
        self.ledger.save()
        return out

    # ---------------- tickets ----------------
    def _new_ticket(self, kind, pair, price, **extra):
        now = self.clock()
        tid = self.ledger.next_id("T")
        t = {"id": tid, "kind": kind, "pair": pair, "ref_price": price, "created": now,
             "expires": now + self.cfg["ticket_ttl_seconds"] * 1000, "state": "pending",
             "mode": self.mode, **extra}
        self.ledger.s["tickets"][tid] = t
        self.ledger.audit("ticket_created", **t)
        self.ledger.save()
        t = dict(t)
        t["confirmar_escribiendo"] = "SI %s" % tid
        t["expira"] = iso(t["expires"])
        return t

    def propose_entry(self, pair, stake=None, reason=""):
        self.preflight()
        stake = float(stake or self.cfg["stake_amount"])
        now = self.clock()
        blockers = risk.entry_blockers(self.ledger, self.cfg, pair, stake, now, self.capital())
        if blockers:
            self.ledger.save()
            raise EngineError("Entrada bloqueada: " + "; ".join(blockers))
        rows = self._candles(pair)
        signal = rows[-1]["enter"]
        f = self.ex.filters(pair)
        if stake < f["min_notional"]:
            raise EngineError("Monto %.2f menor al mínimo de Binance %.2f" % (stake, f["min_notional"]))
        price = self.ex.price(pair)
        stop = price * (1 + self.cfg["stoploss"])
        return self._new_ticket(
            "entry", pair, price, stake=stake, side="BUY", type="MARKET",
            stop_price=round(stop, 8), max_loss=round(stake * -self.cfg["stoploss"], 2),
            strategy_signal=signal, reason=reason,
            aviso=None if signal else "LA ESTRATEGIA NO DA SEÑAL: entrada discrecional.")

    def propose_exit(self, trade_id, reason=""):
        self.preflight()
        t = self.ledger.trade(trade_id)
        if not t or t["status"] != "open":
            raise EngineError("No hay operación abierta %s" % trade_id)
        price = self.ex.price(t["pair"])
        return self._new_ticket(
            "exit", t["pair"], price, trade_id=trade_id, side="SELL", type="MARKET", qty=t["qty"],
            pnl_estimado=round((price * (1 - self.cfg["fee"]) - t["open_rate"]) * t["qty"], 2),
            reason=reason)

    def cancel_ticket(self, tid):
        t = self.ledger.s["tickets"].get(tid)
        if not t or t["state"] != "pending":
            raise EngineError("Ticket %s no está pendiente" % tid)
        t["state"] = "cancelled"
        self.ledger.audit("ticket_cancelled", id=tid)
        self.ledger.save()
        return {"ok": True, "ticket": tid, "estado": "cancelado"}

    def execute_ticket(self, tid, confirmation):
        """Única puerta hacia órdenes. Exige 'SI <ticket>' textual y revalida todo."""
        self.preflight()
        now = self.clock()
        L = self.ledger
        t = L.s["tickets"].get(tid)
        m = CONFIRM_RE.match(confirmation or "")
        if not m or m.group(2).upper() != tid:
            L.audit("confirm_rejected", id=tid, reply=confirmation)
            raise EngineError("Confirmación no válida. El usuario debe escribir exactamente: SI %s" % tid)
        if not t:
            raise EngineError("Ticket %s no existe" % tid)
        if t["state"] != "pending":
            raise EngineError("Ticket %s ya está %s" % (tid, t["state"]))
        if t["mode"] != self.mode:
            raise EngineError("Ticket creado en otro modo (%s)" % t["mode"])
        if now > t["expires"]:
            t["state"] = "expired"
            L.save()
            raise EngineError("Ticket %s expiró; genere uno nuevo." % tid)
        price = self.ex.price(t["pair"])
        drift = abs(price / t["ref_price"] - 1)
        if drift > self.cfg["max_price_drift_pct"]:
            t["state"] = "expired"
            L.save()
            raise EngineError("El precio se movió %.2f%% desde el ticket; genere uno nuevo." % (drift * 100))
        if t["kind"] == "entry":
            blockers = risk.entry_blockers(L, self.cfg, t["pair"], t["stake"], now, self.capital())
            if blockers:
                raise EngineError("Entrada bloqueada: " + "; ".join(blockers))
        t["state"] = "approved"
        L.audit("ticket_approved", id=tid, reply=confirmation, price=price)
        L.s["orders"].append(now)
        L.save()
        try:
            result = self._enter(t, price, now) if t["kind"] == "entry" else self._exit(t, price, now)
        except NetworkError as e:
            # Sin respuesta: la orden pudo ejecutarse. Falla cerrado y pide verificar a mano.
            t["state"] = "unknown"
            L.s["halted"] = "Orden bsa-%s sin respuesta de Binance: verifíquela en Binance" % tid
            L.audit("order_unknown", id=tid, error=str(e))
            L.save()
            raise EngineError("Sin respuesta de Binance al enviar la orden bsa-%s: %s. Puede haberse "
                              "ejecutado. Kill switch activado: revise sus órdenes en Binance antes "
                              "de reanudar. No se reintenta." % (tid, e))
        except ExchangeError as e:
            t["state"] = "failed"
            L.audit("order_failed", id=tid, error=str(e))
            L.save()
            raise EngineError("Binance rechazó la orden: %s (no se reintenta)" % e)
        t["state"] = "executed"
        L.audit("order_executed", id=tid, result=result)
        L.save()
        return result

    # ---------------- ejecución ----------------
    def _enter(self, tk, price, now):
        pair, stake, fee = tk["pair"], tk["stake"], self.cfg["fee"]
        cid = "bsa-%s" % tk["id"]
        if self.mode == "dry_run":
            avg = price * (1 + self.cfg.get("slippage", 0))
            qty = stake / avg * (1 - fee)
            self.ledger.s["wallet"][self.cfg["quote"]] -= stake
        else:
            fs = fill_summary(self.ex.market_buy(pair, stake, cid))
            avg, qty = fs["avg"], fs["qty"] - fs["fee_base"]
            stake = fs["quote"]
        trade = {"id": self.ledger.next_id("TR"), "pair": pair, "status": "open", "open_ts": now,
                 "open_rate": avg, "qty": qty, "stake": stake, "ticket": tk["id"],
                 "stop_rate": avg * (1 + self.cfg["stoploss"]), "stop_order": None}
        if self.mode != "dry_run" and self.cfg.get("stoploss_on_exchange", True):
            sid = "bsa-%s-sl" % trade["id"]
            try:
                self.ex.stop_loss_limit(pair, qty, trade["stop_rate"], sid)
                trade["stop_order"] = sid
            except ExchangeError as e:
                # Falla cerrado: sin stop en el exchange, se avisa fuerte y se bloquea nuevas entradas.
                self.ledger.s["halted"] = "No se pudo colocar el stop de %s: %s" % (trade["id"], e)
                self.ledger.audit("stop_failed", trade=trade["id"], error=str(e))
        self.ledger.s["trades"].append(trade)
        return {"ok": True, "trade": trade, "kill_switch": self.ledger.s.get("halted")}

    def _exit(self, tk, price, now):
        t = self.ledger.trade(tk["trade_id"])
        if not t or t["status"] != "open":
            raise EngineError("La operación ya no está abierta")
        fee = self.cfg["fee"]
        if self.mode == "dry_run":
            avg = price * (1 - self.cfg.get("slippage", 0))
            proceeds = t["qty"] * avg * (1 - fee)
            self.ledger.s["wallet"][self.cfg["quote"]] += proceeds
        else:
            if t.get("stop_order"):
                try:
                    self.ex.cancel(t["pair"], t["stop_order"])
                except ExchangeError as e:
                    # Puede que el stop ya se haya ejecutado: no vender dos veces.
                    o = self.ex.order(t["pair"], t["stop_order"])
                    if o.get("status") == "FILLED":
                        return self._close(t, float(o["cummulativeQuoteQty"]) / float(o["executedQty"]),
                                           float(o["cummulativeQuoteQty"]) * (1 - fee), now,
                                           "stoploss (exchange)")
                    raise e
            fs = fill_summary(self.ex.market_sell(t["pair"], t["qty"], "bsa-%s" % tk["id"]))
            avg, proceeds = fs["avg"], fs["quote"] * (1 - fee)
        return self._close(t, avg, proceeds, now, "manual: " + (tk.get("reason") or "aprobada"))

    def _close(self, t, avg, proceeds, now, reason):
        t.update(status="closed", close_ts=now, close_rate=avg, exit_reason=reason,
                 profit_abs=round(proceeds - t["stake"], 6),
                 profit_pct=round((proceeds / t["stake"] - 1) * 100, 3))
        return {"ok": True, "trade": t}

    def sync_stops(self):
        """Detecta stops ejecutados en el exchange mientras usted no estaba."""
        if self.mode == "dry_run":
            now, changed = self.clock(), []
            for t in self.ledger.open_trades():
                p = self.ex.price(t["pair"])
                if p <= t["stop_rate"]:
                    proceeds = t["qty"] * t["stop_rate"] * (1 - self.cfg["fee"])
                    self.ledger.s["wallet"][self.cfg["quote"]] += proceeds
                    changed.append(self._close(t, t["stop_rate"], proceeds, now, "stoploss (simulado)"))
            self.ledger.save()
            return changed
        self.preflight()
        changed = []
        for t in self.ledger.open_trades():
            if not t.get("stop_order"):
                continue
            o = self.ex.order(t["pair"], t["stop_order"])
            if o.get("status") == "FILLED":
                q = float(o["cummulativeQuoteQty"])
                changed.append(self._close(t, q / float(o["executedQty"]), q * (1 - self.cfg["fee"]),
                                           self.clock(), "stoploss (exchange)"))
        self.ledger.save()
        return changed

    def halt(self, reason):
        self.ledger.s["halted"] = reason or "manual"
        self.ledger.audit("halt", reason=reason)
        self.ledger.save()
        return {"ok": True, "kill_switch": self.ledger.s["halted"],
                "nota": "Bloquea nuevas entradas. Las posiciones abiertas mantienen su stop en el exchange."}

    def resume(self, confirmation):
        if (confirmation or "").strip().upper() != "REANUDAR":
            raise EngineError("Para reanudar, el usuario debe escribir: REANUDAR")
        self.ledger.s["halted"] = None
        self.ledger.audit("resume")
        self.ledger.save()
        return {"ok": True}
