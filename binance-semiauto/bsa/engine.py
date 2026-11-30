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
            "escenario_activo": self.cfg.get("_scenario") or "config.json",
            "timeframe": self.cfg["timeframe"],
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

    def take_profit_pct(self):
        """Primer escalón de minimal_roi: es el objetivo que se coloca en el exchange."""
        tp = risk.roi_target(self.cfg, 0)
        return tp if tp and tp > 0 else None

    def suggest_stake(self, capital):
        """Monto sugerido. Con risk_per_trade_pct: arriesgar ese % del capital si salta el stop."""
        rp, sl = self.cfg.get("risk_per_trade_pct"), -self.cfg["stoploss"]
        if not rp:
            return float(self.cfg["stake_amount"]), "stake_amount fijo de config.json"
        raw = capital * rp / sl
        stake = int(min(raw, self.cfg["max_order_usdt"], capital) * 100) / 100
        how = "capital %.2f x riesgo %.2f%% / stop %.1f%% = %.2f" % (capital, rp * 100, sl * 100, raw)
        if stake < raw:
            how += " (limitado a %.2f por max_order_usdt o saldo)" % stake
        return stake, how

    def _protection_text(self, tp):
        if self.mode == "dry_run":
            return "simuladas: stop%s se revisan con las velas en cada sync_stops" % (
                " y toma de ganancia" if tp else "")
        if not self.cfg.get("stoploss_on_exchange", True):
            return "NINGUNA en el exchange (stoploss_on_exchange=false)"
        if tp and self.cfg.get("take_profit_on_exchange", True):
            return "OCO en Binance: toma de ganancia (LIMIT_MAKER) + stop (STOP_LOSS_LIMIT)"
        return "stop (STOP_LOSS_LIMIT) en Binance; la toma de ganancia se le propondrá al conversar"

    def propose_entry(self, pair, stake=None, reason=""):
        self.preflight()
        now = self.clock()
        capital = self.capital()
        suggested, how = self.suggest_stake(capital)
        stake = float(stake or suggested)
        blockers = risk.entry_blockers(self.ledger, self.cfg, pair, stake, now, capital)
        if blockers:
            self.ledger.save()
            raise EngineError("Entrada bloqueada: " + "; ".join(blockers))
        rows = self._candles(pair)
        signal = rows[-1]["enter"]
        f = self.ex.filters(pair)
        if stake < f["min_notional"]:
            raise EngineError("Monto %.2f menor al mínimo de Binance %.2f" % (stake, f["min_notional"]))
        price = self.ex.price(pair)
        sl, fee, slip = self.cfg["stoploss"], self.cfg["fee"], self.cfg.get("slippage", 0)
        tp = self.take_profit_pct()
        costs = stake * 2 * (fee + slip)
        max_loss = stake * -sl + costs
        return self._new_ticket(
            "entry", pair, price, stake=stake, side="BUY", type="MARKET",
            monto_sugerido=suggested, calculo_monto=how,
            riesgo_pct_capital=round(100 * max_loss / capital, 2) if capital else None,
            stop_price=round(price * (1 + sl), 8), stop_pct=round(sl * 100, 2),
            take_profit_price=round(price * (1 + tp), 8) if tp else None,
            take_profit_pct=round(tp * 100, 2) if tp else None,
            roi_tabla_minutos=self.cfg["minimal_roi"],
            salida_por_senal=self.cfg["strategy"].get("use_exit_signal", True),
            comision_estimada_usdt=round(costs, 2),
            max_loss=round(max_loss, 2),
            ganancia_neta_si_take_profit=round(stake * tp - costs, 2) if tp else None,
            ordenes_de_proteccion=self._protection_text(tp),
            escenario=self.cfg.get("_scenario") or "config.json", timeframe=self.cfg["timeframe"],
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
        tp = self.take_profit_pct()
        trade = {"id": self.ledger.next_id("TR"), "pair": pair, "status": "open", "open_ts": now,
                 "open_rate": avg, "qty": qty, "stake": stake, "ticket": tk["id"],
                 "stop_rate": avg * (1 + self.cfg["stoploss"]), "stop_order": None,
                 "tp_rate": avg * (1 + tp) if tp else None, "tp_order": None, "oco_list": None,
                 "last_check_ts": now}
        if self.mode != "dry_run" and self.cfg.get("stoploss_on_exchange", True):
            self._protect(trade)
        self.ledger.s["trades"].append(trade)
        return {"ok": True, "trade": trade, "kill_switch": self.ledger.s.get("halted")}

    def _protect(self, trade):
        """Coloca OCO (toma de ganancia + stop); si Binance la rechaza, al menos el stop."""
        pair, qty, tid = trade["pair"], trade["qty"], trade["id"]
        sid = "bsa-%s-sl" % tid
        if trade["tp_rate"] and self.cfg.get("take_profit_on_exchange", True):
            try:
                self.ex.oco_sell(pair, qty, trade["tp_rate"], trade["stop_rate"],
                                 "bsa-%s-oco" % tid, "bsa-%s-tp" % tid, sid)
                trade.update(oco_list="bsa-%s-oco" % tid, tp_order="bsa-%s-tp" % tid, stop_order=sid)
                return
            except ExchangeError as e:
                self.ledger.audit("oco_failed", trade=tid, error=str(e))
                trade["aviso"] = "OCO rechazada (%s): solo se colocó el stop." % e
        try:
            self.ex.stop_loss_limit(pair, qty, trade["stop_rate"], sid)
            trade["stop_order"] = sid
        except ExchangeError as e:
            # Falla cerrado: sin stop en el exchange, se avisa fuerte y se bloquea nuevas entradas.
            self.ledger.s["halted"] = "No se pudo colocar el stop de %s: %s" % (tid, e)
            self.ledger.audit("stop_failed", trade=tid, error=str(e))

    def _filled_leg(self, t, now):
        """Si el stop o la toma de ganancia ya se ejecutaron en Binance, cierra la operación."""
        fee = self.cfg["fee"]
        for key, reason in (("stop_order", "stoploss (exchange)"), ("tp_order", "take_profit (exchange)")):
            if not t.get(key):
                continue
            o = self.ex.order(t["pair"], t[key])
            if o.get("status") == "FILLED":
                q = float(o["cummulativeQuoteQty"])
                return self._close(t, q / float(o["executedQty"]), q * (1 - fee), now, reason)
        return None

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
            if t.get("stop_order") or t.get("oco_list"):
                try:
                    if t.get("oco_list"):
                        self.ex.cancel_order_list(t["pair"], t["oco_list"])
                    else:
                        self.ex.cancel(t["pair"], t["stop_order"])
                except ExchangeError as e:
                    # Puede que el stop o la toma de ganancia ya se ejecutaron: no vender dos veces.
                    done = self._filled_leg(t, now)
                    if done:
                        return done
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
        """Detecta stops / tomas de ganancia ejecutados mientras usted no estaba."""
        now, changed = self.clock(), []
        if self.mode == "dry_run":
            for t in self.ledger.open_trades():
                hit = self._simulate_exits(t, now)
                if hit:
                    rate, reason = hit
                    proceeds = t["qty"] * rate * (1 - self.cfg["fee"])
                    self.ledger.s["wallet"][self.cfg["quote"]] += proceeds
                    changed.append(self._close(t, rate, proceeds, now, reason))
                else:
                    t["last_check_ts"] = now
            self.ledger.save()
            return changed
        self.preflight()
        for t in self.ledger.open_trades():
            done = self._filled_leg(t, self.clock())
            if done:
                changed.append(done)
        self.ledger.save()
        return changed

    SIM_INTERVAL, SIM_MS, SIM_MAX_REQ = "5m", 5 * 60000, 30

    def _simulate_exits(self, t, now):
        """dry_run: recorre las velas de 5m desde la última revisión (stop primero, como el
        backtest) y luego el precio actual. Así no se pierde una caída o un pico ocurrido en su
        ausencia."""
        stop, tp = t["stop_rate"], t.get("tp_rate")
        start = t.get("last_check_ts") or t["open_ts"]
        for _ in range(self.SIM_MAX_REQ):
            try:
                batch = self.ex.klines(t["pair"], self.SIM_INTERVAL, limit=1000, start_ms=start)
            except ExchangeError:
                break
            batch = [c for c in batch if c["t"] >= start and c["close_t"] < now]
            for c in batch:
                if c["l"] <= stop:
                    return min(stop, c["o"]), "stoploss (simulado)"
                if tp and c["h"] >= tp:
                    return tp, "take_profit (simulado)"
            if len(batch) < 1000:
                break
            start = batch[-1]["t"] + self.SIM_MS
        p = self.ex.price(t["pair"])
        if p <= stop:
            return stop, "stoploss (simulado)"
        if tp and p >= tp:
            return tp, "take_profit (simulado)"
        return None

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
