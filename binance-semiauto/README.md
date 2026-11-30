# binance-semiauto

Operador **semi-automático** para una cuenta personal de **Binance spot** (Binance Colombia / Binance.com),
controlado desde Claude. Claude analiza y propone; **usted aprueba cada orden** escribiendo `SI <ticket>`;
el servidor revalida los límites y ejecuta.

Está construido con las buenas prácticas de **Freqtrade**, sin depender de Freqtrade ni de ninguna
librería externa: solo Python 3.10+ estándar, para que pueda auditar el 100 % del código (≈1.000 líneas).

## Arquitectura

```
Usted ──"SI T0007"──► Claude (skill binance-semiauto)
                         │  herramientas MCP
                         ▼
                  server.py (local, en su equipo)
                  ├─ strategy.py   EMA 21/55 + RSI + volumen, solo velas cerradas
                  ├─ risk.py       límites duros + protections (no los decide Claude)
                  ├─ engine.py     tickets de un solo uso, expiran en 120 s, revalidan precio
                  ├─ ledger.py     estado + bitácora de auditoría append-only
                  └─ exchange.py   API Binance firmada (HMAC), claves solo por variables de entorno
                         │
                         ▼
                  Binance  (dry_run → testnet → live)
```

## Buenas prácticas de Freqtrade incluidas

| Práctica Freqtrade | Aquí |
|---|---|
| `dry_run` por defecto | `mode: "dry_run"`: precios reales, billetera simulada |
| Entorno de pruebas | `mode: "testnet"` (testnet.binance.vision, dinero ficticio, órdenes reales) |
| `live` consciente | `mode: "live"` exige además `"live_confirmed": true` |
| `stoploss` obligatorio | Sin stoploss negativo la configuración no carga |
| `stoploss_on_exchange` | Tras cada compra se coloca en Binance una OCO (toma de ganancia LIMIT_MAKER + STOP_LOSS_LIMIT); si Binance rechaza la OCO, al menos el stop. Protege aunque su PC esté apagado |
| `minimal_roi` | Tabla de toma de ganancia por minutos abiertos |
| `pair_whitelist` | Solo opera pares listados |
| `max_open_trades`, `stake_amount` | Posiciones y monto por operación limitados |
| Protections | `CooldownPeriod`, `StoplossGuard`, `MaxDrawdown` + pérdida diaria máxima + órdenes por día |
| Sin look-ahead | La vela en curso se descarta; en backtest se entra al *open* de la vela siguiente |
| Backtest con comisiones | Comisión y slippage en ambos lados; se compara con "comprar y mantener" |
| Filtros del exchange | Respeta LOT_SIZE, PRICE_FILTER y MIN_NOTIONAL |
| Kill switch (`/stopentry`) | Herramienta `halt`; reanudar exige escribir `REANUDAR` |

## Seguridad: cuatro capas antes de que se mueva un dólar

1. **Clave API sin retiros.** En modo `live`, el servidor consulta `apiRestrictions` al arrancar y **se niega
   a operar** si la clave permite retiros, margen, futuros o transferencias, o si no tiene lista blanca de IP.
2. **Aprobación en el cliente.** Configure Claude para pedir permiso en cada llamada a `execute_ticket`
   (en Claude Desktop elija siempre *Permitir una vez*, nunca *Permitir siempre*; en Claude Code ya viene
   `.claude/settings.json` con `ask`).
3. **Confirmación textual por ticket.** `execute_ticket` solo acepta `SI T0007` para el ticket T0007. Un "sí"
   genérico, "sí a todo" o el número de otro ticket se rechazan. Cada ticket es de un solo uso, expira a los
   120 s y se anula si el precio se movió más de 0,5 %.
4. **Límites duros en el servidor.** Whitelist, monto máximo, posiciones máximas, pérdida diaria, protections y
   kill switch se revalidan en el momento de ejecutar. Claude no puede modificarlos: viven en `config.json`.

Todo queda en `state/audit-<modo>.jsonl` (quién confirmó qué, cuándo y a qué precio).

> **Honestidad sobre la capa 3:** técnicamente es Claude quien transmite su texto al servidor. La garantía
> real de que *usted* aprobó es la capa 2 (el cuadro de permiso del cliente). No desactive esa capa.

## Instalación

### 1. Preparar
```bash
git clone <este repo> && cd binance-semiauto
```
```bash
cp config.example.json config.json
```
```bash
python -m unittest tests.test_all
```

### 2. Claves de Testnet
1. Entre a https://testnet.binance.vision, inicie sesión con GitHub y genere una clave HMAC.
2. Péguela **solo** en el archivo de configuración de Claude (paso 3), nunca en el chat.

### 3. Conectar a Claude Desktop
Copie el contenido de `claude_desktop_config.example.json` en el `claude_desktop_config.json` de Claude
Desktop (Configuración → Desarrollador → Editar configuración), ajuste las rutas y reinicie Claude.
Ponga `"mode": "testnet"` en `config.json`.

Para Claude Code:
```bash
claude mcp add binance -e BSA_CONFIG=$PWD/config.json -e BINANCE_API_KEY=... -e BINANCE_API_SECRET=... -- python3 $PWD/server.py
```

### 4. Cargar el skill
Suba la carpeta `skill/binance-semiauto` como skill (Claude Desktop: Configuración → Capacidades → Skills),
o cópiela en `~/.claude/skills/` para Claude Code.

### 5. Usar
- "¿Cómo está mi cuenta?" → `status`
- "Analiza BTC y ETH" → `analyze`
- "Haz un backtest de SOL a 180 días" → `backtest`
- "¿Qué escenarios hay?" → `scenarios`; "Backtest de BTC con el escenario b_tendencia_4h" → `backtest` con `scenario`
- "Compra 20 USDT de BTC" → ticket → usted escribe `SI T0003` → se ejecuta
- "Para todo" → `halt`

## Ruta recomendada a dinero real

| Fase | Duración | Criterio para avanzar |
|---|---|---|
| `dry_run` | 1–2 semanas | Entiende cada ticket; el registro cuadra |
| `testnet` | 2 semanas | Órdenes y OCO (stop + toma de ganancia) se colocan sin errores; `sync_stops` detecta lo ejecutado |
| `live` pequeño | 1 mes | `stake_amount` 10–20 USDT, `max_daily_loss_usdt` bajo, solo con saldo que puede perder |

Para `live`:
- Clave **nueva**, solo *Enable Reading* + *Enable Spot & Margin Trading* (sin habilitar margen en la cuenta).
- **Restringida a su IP**. Retiros desactivados.
- `"mode": "live", "live_confirmed": true` en `config.json`.
- Opcional: subcuenta de Binance con saldo acotado.

## Personalizar la estrategia
Los parámetros están en `config.json > strategy`. La lógica está en `bsa/strategy.py::populate` (equivalente a
`populate_indicators` / `populate_entry_trend` / `populate_exit_trend` de Freqtrade). Después de cualquier cambio:
backtest → dry_run → testnet. Desconfíe de resultados de backtest demasiado buenos (sobreajuste).

## Qué aprueba en cada ticket
Cada ticket de compra muestra: par, monto (y cómo se calculó), precio de referencia, stop-loss, toma de
ganancia, comisiones estimadas, pérdida máxima (en USDT y % del capital), ganancia neta si toca el
objetivo, qué órdenes de protección quedan en Binance, escenario y temporalidad. Nada se ejecuta sin
`SI <ticket>`. Opciones de `config.json`:
- `active_scenario`: nombre de un archivo de `scenarios/` (sin `.json`) para operar con esos parámetros.
  `null` = usar los de `config.json`. Nunca cambia modo, montos ni límites.
- `risk_per_trade_pct`: por ejemplo `0.01` = el monto sugerido es el que pierde 1 % del capital si salta el
  stop (tope `max_order_usdt`). `null` = `stake_amount` fijo.
- `take_profit_on_exchange`: `true` = la toma de ganancia (primer escalón de `minimal_roi`) va en la OCO.
  Los escalones posteriores del ROI se le proponen al conversar.
- En `dry_run`, `sync_stops` recorre las velas de 5 minutos desde la última revisión, así detecta un stop o
  una toma de ganancia ocurridos mientras usted no estaba.

## Backtest y escenarios
`backtest` usa por defecto 730 días e informa, además de lo básico:
- drawdown sobre la curva marcada a mercado (incluye pérdida flotante), en USDT, % del stake y % del capital;
- protections simuladas como en vivo (cooldown, StoplossGuard, MaxDrawdown, pérdida diaria, órdenes por día);
- salidas `roi_sin_ganancia` separadas (el ROI 0 % cierra con pérdida por comisiones);
- expectativa por operación, racha perdedora, costos y tiempo en mercado;
- `validacion_fuera_de_muestra`: mismos parámetros en la primera y la segunda mitad del periodo;
- `montecarlo_proximo_anio`: rango P5–P95 del resultado de un año remuestreando las operaciones.

`scenarios/*.json` guarda configuraciones de estrategia alternativas con su validación histórica
(2023–2026, 5 pares). Un escenario solo cambia el backtest; para operarlo copie sus valores a `config.json`
y vuelva a pasar por dry_run. Filtros nuevos y opcionales en `strategy`: `trend_ema` (solo entra sobre esa
EMA) y `use_exit_signal` (false = solo salen stop y ROI).

## Limitaciones conocidas
- Una sola estrategia y temporalidad; un par por backtest. El límite `max_open_trades` entre pares no se
  simula (cada par se prueba por separado).
- El backtest asume que el stop se llena al precio de stop (o al *open* si hay gap); en caídas violentas el
  STOP_LOSS_LIMIT real puede no llenarse si el precio atraviesa el límite (margen de 0,5 %).
- No hay alertas push: el sistema solo actúa mientras usted conversa con Claude. Las posiciones abiertas
  quedan protegidas por el stop en el exchange.
- Probado con pruebas unitarias y simulaciones; la conexión real a Testnet debe verificarla en su equipo.

**Aviso:** esto es una herramienta, no una recomendación de inversión. Operar criptoactivos implica riesgo de
pérdida total. Consulte a su contador sobre la declaración ante la DIAN.
