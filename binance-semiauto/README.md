# binance-semiauto

Operador **semi-automático** para una cuenta personal de **Binance spot** (Binance Colombia / Binance.com),
controlado desde Claude. Claude analiza y propone; **usted aprueba cada orden** escribiendo `SI <ticket>`;
el servidor revalida los límites y ejecuta.

Está construido con las buenas prácticas de **Freqtrade**, sin depender de Freqtrade ni de ninguna
librería externa: solo Python 3.10+ estándar, para que pueda auditar el 100 % del código (≈1.000 líneas).

> Guía paso a paso para Windows (45 minutos, de cero a Claude Desktop en modo simulado):
> *Guía de configuración Binance semi-automático con Claude (Windows)*, en los archivos del proyecto de Claude.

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

**Falla cerrado.** Si Binance no responde al enviar una orden (caída de red, timeout), el servidor no sabe si
se ejecutó: marca el ticket como `unknown`, **activa el kill switch** y pide verificar en Binance la orden
`bsa-<ticket>` antes de reanudar. Nunca reintenta una orden. Si el stop-loss no se pudo colocar tras una compra,
también activa el kill switch.

> **Honestidad sobre la capa 3:** técnicamente es Claude quien transmite su texto al servidor. La garantía
> real de que *usted* aprobó es la capa 2 (el cuadro de permiso del cliente). No desactive esa capa.

## Instalación

### 1. Preparar
```bash
git clone https://github.com/rcacunnag-ctrl/General.git
```
```bash
cd General/binance-semiauto
```
```bash
cp config.example.json config.json
```
En Windows (PowerShell) use `Copy-Item config.example.json config.json` y `py` en lugar de `python3`.

### 2. Probar
```bash
python3 -m unittest discover -s tests -v
```
Debe terminar en `OK` con 33 pruebas:

| Archivo | Qué prueba |
|---|---|
| `tests/test_all.py` (24) | Firma HMAC, configuración, estrategia sin look-ahead, backtest, riesgo, tickets, protocolo |
| `tests/test_e2e_mcp.py` (9) | **Punta a punta:** arranca `server.py` como lo hace Claude, le habla MCP por stdio y lo conecta a un Binance falso local que verifica cada firma. Cubre `dry_run` completo, `testnet` con compra + stop en el exchange + stop ejecutado detectado por `sync_stops`, venta manual que cancela el stop primero, venta que no se duplica si el stop ya se ejecutó, caída de red al enviar una orden (kill switch, sin reintento) y `live` negándose a operar con una clave que permite retiros o no tiene IP |

Ninguna prueba toca Binance real ni usa claves reales.

Luego, en su equipo, verifique la conexión real con Binance (solo lectura, sin claves, sin órdenes,
no toca su `state/`):
```bash
python3 smoke_test.py
```
Debe terminar en `RESULTADO: TODO OK`. Si dice `HTTP 451` o `No se pudo conectar`, revise VPN o firewall.

### 3. Claves de Testnet
1. Entre a https://testnet.binance.vision, inicie sesión con GitHub y genere una clave HMAC.
2. Péguela **solo** en el archivo de configuración de Claude (paso 4), nunca en el chat.

### 4. Conectar a Claude Desktop
Copie el contenido de `claude_desktop_config.example.json` en el `claude_desktop_config.json` de Claude
Desktop (Configuración → Desarrollador → Editar configuración), ajuste las rutas y reinicie Claude por completo.
En Windows use la ruta completa de `python.exe` (`py -c "import sys; print(sys.executable)"`) y barras dobles `\\`
en el JSON. El servidor `binance` debe aparecer como *running* en Configuración → Desarrollador.
Empiece en `dry_run` (las claves no se usan) y pase a `"mode": "testnet"` cuando el simulado cuadre.

Para Claude Code:
```bash
claude mcp add binance -e BSA_CONFIG=$PWD/config.json -e BINANCE_API_KEY=... -e BINANCE_API_SECRET=... -- python3 $PWD/server.py
```

### 5. Cargar el skill
Comprima el contenido de la carpeta `skill/binance-semiauto` en un ZIP, con `SKILL.md` en la raíz (PowerShell:
`Compress-Archive -Path skill\binance-semiauto\* -DestinationPath binance-semiauto-skill.zip`) y súbalo en
Claude Desktop → Configuración → Capacidades → Skills. Para Claude Code, copie la carpeta en `~/.claude/skills/`.

El skill le fija a Claude las reglas: un ticket por orden, nunca ejecutar sin su `SI <ticket>`, no reintentar,
no pedir claves y no sugerir subir límites.

### 6. Usar
Cuando Claude Desktop pida permiso para `execute_ticket` o `resume`, elija **Permitir una vez**.

- "¿Cómo está mi cuenta?" → `status` + `sync_stops`
- "Analiza BTC y ETH" → `analyze`
- "Haz un backtest de SOL a 180 días" → `backtest`
- "¿Qué escenarios hay?" → `scenarios`; "Backtest de BTC con el escenario b_tendencia_4h" → `backtest` con `scenario`
- "Compra 20 USDT de BTC" → ticket → usted escribe `SI T0003` → se ejecuta
- "Cierra la operación de BTC" → ticket de venta → `SI T0004`
- "Para todo" → `halt`; para reanudar usted escribe `REANUDAR`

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

## Solución de problemas

| Síntoma | Causa probable | Solución |
|---|---|---|
| El servidor `binance` no aparece o muestra error | Ruta de Python o de `server.py` mal escrita, o barras simples en el JSON | Revise rutas y use `\\` en el JSON |
| "No existe config.json" | No se creó la copia o `BSA_CONFIG` apunta a otra ruta | Copie `config.example.json` a `config.json` |
| "Faltan BINANCE_API_KEY" | Modo `testnet` o `live` sin claves | Agréguelas en `claude_desktop_config.json` |
| HTTP 401 o "Invalid API-key" | Clave del Testnet usada en `live` o al revés, o clave reiniciada | Genere la clave del entorno correcto |
| "Timestamp for this request" | Reloj del equipo desfasado | Sincronice la hora del sistema |
| "Clave API insegura" / "ipRestrict" | La clave permite retiros, margen o futuros, o no tiene IP | Corrija los permisos en Binance |
| HTTP 451 | Binance bloquea la ubicación o la VPN | Desactive la VPN |
| "No se pudo conectar con Binance" | Sin internet, firewall o proxy | Revise la red y corra `smoke_test.py` |
| "Sin respuesta de Binance ... Puede haberse ejecutado" | Caída de red al enviar la orden | Revise en Binance la orden `bsa-<ticket>`; luego escriba `REANUDAR` |
| "Ticket expiró" o "el precio se movió" | Pasaron más de 120 s o el precio varió más de 0,5 % | Pida un ticket nuevo |

## Limitaciones conocidas
- Una sola estrategia y temporalidad; un par por backtest. El límite `max_open_trades` entre pares no se
  simula (cada par se prueba por separado).
- El backtest asume que el stop se llena al precio de stop (o al *open* si hay gap); en caídas violentas el
  STOP_LOSS_LIMIT real puede no llenarse si el precio atraviesa el límite (margen de 0,5 %).
- No hay alertas push: el sistema solo actúa mientras usted conversa con Claude. Las posiciones abiertas
  quedan protegidas por el stop en el exchange.
- Una orden sin respuesta de Binance no se reconcilia sola: el kill switch obliga a revisarla a mano.
- Probado con 24 pruebas unitarias y 9 de punta a punta contra un Binance simulado. La conexión real se verifica
  en su equipo con `smoke_test.py` (lectura) y luego en Testnet (órdenes con dinero ficticio).

**Aviso:** esto es una herramienta, no una recomendación de inversión. Operar criptoactivos implica riesgo de
pérdida total. Consulte a su contador sobre la declaración ante la DIAN.
