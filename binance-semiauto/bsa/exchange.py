"""Cliente mínimo de la API spot de Binance (sin dependencias externas).

- Las claves se leen SOLO de variables de entorno (BINANCE_API_KEY / BINANCE_API_SECRET);
  nunca pasan por el chat ni por los argumentos de las herramientas.
- En dry_run no se usan claves: datos públicos reales + billetera simulada.
- En live se verifica al arrancar que la clave NO permita retiros, margen ni futuros.
"""
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, ROUND_DOWN

URLS = {
    "live": "https://api.binance.com",
    "testnet": "https://testnet.binance.vision",
    "dry_run": "https://api.binance.com",
}
UA = "binance-semiauto/1.0"


class ExchangeError(RuntimeError):
    pass


class NetworkError(ExchangeError):
    """No hubo respuesta de Binance: no se sabe si la orden llegó."""


def sign(secret, query):
    return hmac.new(secret.encode(), query.encode(), hashlib.sha256).hexdigest()


def _dec(x):
    return Decimal(str(x))


def floor_step(value, step):
    """Redondea hacia abajo al múltiplo de step (LOT_SIZE / PRICE_FILTER)."""
    v, s = _dec(value), _dec(step)
    if s == 0:
        return v
    return (v / s).to_integral_value(rounding=ROUND_DOWN) * s


class Binance:
    def __init__(self, mode, http=None):
        self.mode = mode
        self.base = os.environ.get("BSA_BASE_URL") or URLS[mode]
        self._http = http or self._urllib
        self._filters = {}
        self._time_offset = 0
        self.key = os.environ.get("BINANCE_API_KEY", "")
        self.secret = os.environ.get("BINANCE_API_SECRET", "")

    # ---------- transporte ----------
    @staticmethod
    def _urllib(method, url, headers):
        req = urllib.request.Request(url, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(errors="replace")
        except (urllib.error.URLError, OSError) as e:  # sin red, DNS, proxy, timeout
            raise NetworkError("No se pudo conectar con Binance (%s): %s. Revise internet, VPN o "
                                "firewall." % (url.split("?")[0], getattr(e, "reason", e)))

    def _request(self, method, path, params=None, signed=False):
        params = dict(params or {})
        headers = {"User-Agent": UA}
        if signed:
            if not (self.key and self.secret):
                raise ExchangeError("Faltan BINANCE_API_KEY / BINANCE_API_SECRET en el entorno.")
            params["timestamp"] = int(time.time() * 1000) + self._time_offset
            params["recvWindow"] = 5000
            q = urllib.parse.urlencode(params)
            q += "&signature=" + sign(self.secret, q)
            headers["X-MBX-APIKEY"] = self.key
        else:
            q = urllib.parse.urlencode(params)
        url = self.base + path + ("?" + q if q else "")
        status, body = self._http(method, url, headers)
        try:
            data = json.loads(body) if body else {}
        except ValueError:
            data = {"raw": body[:300]}
        if status != 200:
            msg = data.get("msg") if isinstance(data, dict) else body[:300]
            if status == 451:
                msg = "Binance bloquea esta ubicación/IP (451)."
            raise ExchangeError("Binance %s %s -> HTTP %s: %s" % (method, path, status, msg))
        return data

    # ---------- público ----------
    def sync_time(self):
        server = self._request("GET", "/api/v3/time")["serverTime"]
        self._time_offset = int(server - time.time() * 1000)

    def klines(self, symbol, interval, limit=500, start_ms=None):
        p = {"symbol": symbol, "interval": interval, "limit": limit}
        if start_ms:
            p["startTime"] = int(start_ms)
        rows = self._request("GET", "/api/v3/klines", p)
        return [{"t": r[0], "o": float(r[1]), "h": float(r[2]), "l": float(r[3]),
                 "c": float(r[4]), "v": float(r[5]), "close_t": r[6]} for r in rows]

    def price(self, symbol):
        return float(self._request("GET", "/api/v3/ticker/price", {"symbol": symbol})["price"])

    def filters(self, symbol):
        if symbol not in self._filters:
            info = self._request("GET", "/api/v3/exchangeInfo", {"symbol": symbol})
            s = info["symbols"][0]
            if s.get("status") != "TRADING":
                raise ExchangeError("%s no está en estado TRADING" % symbol)
            f = {x["filterType"]: x for x in s["filters"]}
            notional = f.get("NOTIONAL") or f.get("MIN_NOTIONAL") or {}
            self._filters[symbol] = {
                "step": f["LOT_SIZE"]["stepSize"], "min_qty": float(f["LOT_SIZE"]["minQty"]),
                "tick": f["PRICE_FILTER"]["tickSize"],
                "min_notional": float(notional.get("minNotional", 0)),
                "base": s["baseAsset"], "quote": s["quoteAsset"],
            }
        return self._filters[symbol]

    # ---------- firmado ----------
    def check_key_restrictions(self):
        """Solo en live (testnet no tiene /sapi). Rechaza claves peligrosas."""
        r = self._request("GET", "/sapi/v1/account/apiRestrictions", signed=True)
        bad = [k for k in ("enableWithdrawals", "enableMargin", "enableFutures",
                           "permitsUniversalTransfer", "enableInternalTransfer") if r.get(k)]
        if bad:
            raise ExchangeError("Clave API insegura, desactive: %s" % ", ".join(bad))
        if not r.get("ipRestrict"):
            raise ExchangeError("La clave API debe tener lista blanca de IP (ipRestrict).")
        if not r.get("enableSpotAndMarginTrading"):
            raise ExchangeError("La clave no tiene permiso de trading spot.")
        return r

    def balances(self):
        acc = self._request("GET", "/api/v3/account", {"omitZeroBalances": "true"}, signed=True)
        return {b["asset"]: float(b["free"]) + float(b["locked"]) for b in acc["balances"]
                if float(b["free"]) + float(b["locked"]) > 0}

    def free(self, asset):
        acc = self._request("GET", "/api/v3/account", {"omitZeroBalances": "true"}, signed=True)
        for b in acc["balances"]:
            if b["asset"] == asset:
                return float(b["free"])
        return 0.0

    def market_buy(self, symbol, quote_qty, client_id):
        return self._request("POST", "/api/v3/order", {
            "symbol": symbol, "side": "BUY", "type": "MARKET",
            "quoteOrderQty": str(_dec(quote_qty).quantize(Decimal("0.01"), ROUND_DOWN)),
            "newClientOrderId": client_id, "newOrderRespType": "FULL"}, signed=True)

    def market_sell(self, symbol, qty, client_id):
        f = self.filters(symbol)
        q = floor_step(qty, f["step"])
        return self._request("POST", "/api/v3/order", {
            "symbol": symbol, "side": "SELL", "type": "MARKET", "quantity": str(q),
            "newClientOrderId": client_id, "newOrderRespType": "FULL"}, signed=True)

    def stop_loss_limit(self, symbol, qty, stop_price, client_id):
        """Stop en el exchange: protege la posición aunque Claude o su equipo estén apagados."""
        f = self.filters(symbol)
        q = floor_step(qty, f["step"])
        stop = floor_step(stop_price, f["tick"])
        limit = floor_step(stop_price * 0.995, f["tick"])  # margen para llenarse en caída rápida
        return self._request("POST", "/api/v3/order", {
            "symbol": symbol, "side": "SELL", "type": "STOP_LOSS_LIMIT", "timeInForce": "GTC",
            "quantity": str(q), "stopPrice": str(stop), "price": str(limit),
            "newClientOrderId": client_id}, signed=True)

    def oco_sell(self, symbol, qty, take_profit, stop_price, list_id, tp_id, sl_id):
        """OCO de venta: toma de ganancia (LIMIT_MAKER) + stop (STOP_LOSS_LIMIT). Si una se ejecuta,
        Binance cancela la otra. Queda en el exchange aunque Claude o su equipo estén apagados."""
        f = self.filters(symbol)
        q = floor_step(qty, f["step"])
        tp = floor_step(take_profit, f["tick"])
        stop = floor_step(stop_price, f["tick"])
        limit = floor_step(stop_price * 0.995, f["tick"])
        return self._request("POST", "/api/v3/orderList/oco", {
            "symbol": symbol, "side": "SELL", "quantity": str(q), "listClientOrderId": list_id,
            "aboveType": "LIMIT_MAKER", "abovePrice": str(tp), "aboveClientOrderId": tp_id,
            "belowType": "STOP_LOSS_LIMIT", "belowStopPrice": str(stop), "belowPrice": str(limit),
            "belowTimeInForce": "GTC", "belowClientOrderId": sl_id}, signed=True)

    def cancel_order_list(self, symbol, list_id):
        return self._request("DELETE", "/api/v3/orderList",
                             {"symbol": symbol, "listClientOrderId": list_id}, signed=True)

    def cancel(self, symbol, client_id):
        return self._request("DELETE", "/api/v3/order",
                             {"symbol": symbol, "origClientOrderId": client_id}, signed=True)

    def order(self, symbol, client_id):
        return self._request("GET", "/api/v3/order",
                             {"symbol": symbol, "origClientOrderId": client_id}, signed=True)


def fill_summary(resp):
    """Precio medio, cantidad neta y comisión a partir de una respuesta FULL."""
    qty = float(resp.get("executedQty", 0))
    quote = float(resp.get("cummulativeQuoteQty", 0))
    fee_base = sum(float(f["commission"]) for f in resp.get("fills", [])
                   if f.get("commissionAsset") and resp.get("symbol", "").startswith(f["commissionAsset"]))
    return {"qty": qty, "quote": quote, "avg": (quote / qty) if qty else 0.0, "fee_base": fee_base}
