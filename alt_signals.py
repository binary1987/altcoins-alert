#!/usr/bin/env python3
# alt_signals.py
import os
import json
import time
import urllib.error
import urllib.request
import urllib.parse
from datetime import datetime, timezone

MARKET_CHART_URL = "https://api.coingecko.com/api/v3/coins/{id}/market_chart"

# symbol -> id de CoinGecko
PAIRS = {
    "ETHBTC": "ethereum",
    "SOLBTC": "solana",
    "BNBBTC": "binancecoin",
    "XRPBTC": "ripple",
    "TRXBTC": "tron",
    "HYPEBTC": "hyperliquid",
    "PAXGBTC": "pax-gold",
    "ZECBTC": "zcash",
}

PAIR_NAMES = {
    "ETHBTC": "Ethereum",
    "SOLBTC": "Solana",
    "BNBBTC": "BNB",
    "XRPBTC": "XRP",
    "TRXBTC": "TRON",
    "HYPEBTC": "Hyperliquid",
    "PAXGBTC": "PAX Gold",
    "ZECBTC": "Zcash",
}

RSI_OVERBOUGHT = 75
RSI_OVERSOLD = 25

# Umbrales de la condicion COMBINADA (diario Y semanal a la vez). El diario
# coincide con el umbral individual (75/25), pero el semanal es mas laxo
# (60/40) porque el RSI semanal rara vez llega a 75/25 al mismo tiempo que
# el diario.
RSI_COMBO_WEEKLY_OVERBOUGHT = 60
RSI_COMBO_WEEKLY_OVERSOLD = 40

STATE_FILE = "alerted_today.json"


def load_state(path=STATE_FILE):
    """
    Carga el estado de alertas. Tiene dos partes con vida distinta:
    - "sent": alertas de RSI en zona extrema, se resetea cada dia (UTC).
    - "div_state": ultimo precio del extremo que disparo cada divergencia,
      NO se resetea por fecha, solo cambia cuando aparece un pico/valle
      nuevo de verdad (asi no se repite el aviso mientras sea "la misma"
      divergencia, ni siquiera al dia siguiente).
    Si el archivo no existe, esta vacio, esta corrupto o no es un diccionario,
    se empieza de cero; si existia pero no se pudo leer, se avisa en el log.
    """
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    data = {}
    if os.path.exists(path):
        try:
            with open(path) as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError(f"se esperaba un diccionario y es {type(data).__name__}")
        except Exception as e:
            print(f"Aviso: el archivo de estado {path} está corrupto ({e}), se empieza de cero")
            data = {}

    if data.get("date") != today:
        data["date"] = today
        data["sent"] = []

    if not isinstance(data.get("sent"), list):
        data["sent"] = []
    if not isinstance(data.get("div_state"), dict):
        data["div_state"] = {}
    return data


def write_text_atomic(path, text):
    """Escribe el archivo entero o nada (temporal + renombrado), para que un
    corte a mitad de escritura no deje el estado o el historico a medias."""
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def save_state(data, path=STATE_FILE):
    write_text_atomic(path, json.dumps(data))


def divergence_key_changed(state, key, price, tolerance=1e-6):
    """
    Compara el precio del extremo actual con el ultimo guardado para esa
    clave. Devuelve True si es una divergencia "nueva" (primera vez, o el
    extremo ha cambiado de verdad), False si sigue siendo la misma.
    """
    last_price = state["div_state"].get(key)
    if last_price is None:
        return True
    if last_price == 0:
        return price != 0
    return abs(price - last_price) / abs(last_price) > tolerance


def cg_headers():
    api_key = os.environ.get("COINGECKO_API_KEY")
    return {"x-cg-demo-api-key": api_key} if api_key else {}


def get_market_chart_btc(coin_id, days=365, retries=3, retry_delay=10):
    """
    Precios del par en BTC (vs_currency=btc), ultimos 'days' dias.

    Reintenta automaticamente ante fallos de red/timeout (hasta 'retries'
    veces, con 'retry_delay' segundos de espera entre intentos), para que
    un timeout puntual de CoinGecko no tire la ejecucion de ese par.
    """
    url = MARKET_CHART_URL.format(id=coin_id)
    params = urllib.parse.urlencode({"vs_currency": "btc", "days": days})
    full_url = f"{url}?{params}"

    last_error = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(full_url, headers=cg_headers())
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read().decode())
            return data["prices"]
        except Exception as e:
            last_error = e
            print(f"Aviso: fallo al pedir {coin_id} (intento {attempt}/{retries}): {e}")
            if attempt < retries:
                time.sleep(retry_delay)

    raise last_error


def group_last(prices, keyfunc):
    groups = {}
    order = []
    for ts, price in prices:
        dt = datetime.fromtimestamp(ts / 1000, tz=timezone.utc)
        key = keyfunc(dt)
        if key not in groups:
            order.append(key)
        groups[key] = price
    return [groups[k] for k in order]


def compute_rsi(closes, period=14):
    if len(closes) < 3:
        return None
    period = min(period, len(closes) - 1)
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gains = [d if d > 0 else 0 for d in deltas]
    losses = [-d if d < 0 else 0 for d in deltas]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(deltas)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def compute_rsi_series(closes, period=14):
    if len(closes) < period + 2:
        return []

    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gains = [d if d > 0 else 0 for d in deltas]
    losses = [-d if d < 0 else 0 for d in deltas]

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    def rsi_value(ag, al):
        if al == 0:
            return 100.0
        rs = ag / al
        return 100 - (100 / (1 + rs))

    rsis = [rsi_value(avg_gain, avg_loss)]
    for i in range(period, len(deltas)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        rsis.append(rsi_value(avg_gain, avg_loss))

    return rsis


def find_extrema(values, order, min_distance):
    peaks = []
    troughs = []
    n = len(values)
    i = order
    while i < n - order:
        window_before = values[max(0, i - order):i]
        window_after = values[i + 1:i + 1 + order]

        if window_before and window_after:
            is_peak = all(values[i] >= v for v in window_before) and all(values[i] >= v for v in window_after)
            is_trough = all(values[i] <= v for v in window_before) and all(values[i] <= v for v in window_after)

            if is_peak:
                peaks.append(i)
                i += min_distance
                continue
            if is_trough:
                troughs.append(i)
                i += min_distance
                continue
        i += 1

    return peaks, troughs


def detect_divergence(closes, order=3, min_distance=5, rsi_period=14):
    """Compara los 2 ultimos picos/valles de precio contra los de RSI para
    detectar divergencia. Devuelve (direccion, precio_del_extremo) o
    (None, None). El precio_del_extremo identifica el pico/valle concreto
    que genera la señal, para poder distinguir una divergencia "nueva" de
    una que sigue activa por el mismo punto de siempre."""
    rsi_series = compute_rsi_series(closes, period=rsi_period)
    if len(rsi_series) < order * 2 + min_distance + 2:
        return None, None

    aligned_closes = closes[-len(rsi_series):]
    peaks, troughs = find_extrema(aligned_closes, order, min_distance)

    bearish = False
    bearish_price = None
    if len(peaks) >= 2:
        i1, i2 = peaks[-2], peaks[-1]
        if aligned_closes[i2] > aligned_closes[i1] and rsi_series[i2] < rsi_series[i1]:
            bearish = True
            bearish_price = aligned_closes[i2]

    bullish = False
    bullish_price = None
    if len(troughs) >= 2:
        i1, i2 = troughs[-2], troughs[-1]
        if aligned_closes[i2] < aligned_closes[i1] and rsi_series[i2] > rsi_series[i1]:
            bullish = True
            bullish_price = aligned_closes[i2]

    if bearish and bullish:
        return None, None  # señales mixtas, no alertamos para evitar ruido
    if bearish:
        return "bajista", bearish_price
    if bullish:
        return "alcista", bullish_price
    return None, None


def zone_info(rsi):
    """Devuelve (etiqueta, emoji_color) o (None, None) si no esta en zona extrema."""
    if rsi is None:
        return None, None
    if rsi >= RSI_OVERBOUGHT:
        return "sobrecompra", "🔴"
    if rsi <= RSI_OVERSOLD:
        return "sobreventa", "🟢"
    return None, None


def rsi_combo_info(rsi_daily, rsi_weekly):
    """
    Condicion combinada: RSI diario Y semanal en zona extrema a la vez.
    Devuelve (etiqueta, emoji_color) o (None, None).
    """
    if rsi_daily is None or rsi_weekly is None:
        return None, None
    if rsi_daily >= RSI_OVERBOUGHT and rsi_weekly >= RSI_COMBO_WEEKLY_OVERBOUGHT:
        return "sobrecompra", "🔴"
    if rsi_daily <= RSI_OVERSOLD and rsi_weekly <= RSI_COMBO_WEEKLY_OVERSOLD:
        return "sobreventa", "🟢"
    return None, None


def send_telegram(msg, retries=3):
    """
    Envia el mensaje a Telegram con reintentos. Un fallo puntual de red
    (timeout, 5xx, 429) ya no tumba el job a la primera: se reintenta con una
    pausa creciente. Un error permanente (token o chat_id mal, mensaje mal
    formado) no se reintenta porque fallaria igual. Si tras los reintentos
    sigue fallando, se lanza la excepcion como antes.
    """
    token = os.environ.get("TELEGRAM_BOT_TOKEN_ALT")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": msg}).encode()

    last_error = None
    for attempt in range(1, retries + 1):
        try:
            urllib.request.urlopen(url, data=data, timeout=20)
            return
        except urllib.error.HTTPError as e:
            if e.code != 429 and e.code < 500:
                raise
            last_error = e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_error = e
        print(f"Aviso: fallo al enviar a Telegram (intento {attempt}/{retries}): {last_error}")
        if attempt < retries:
            time.sleep(3 * attempt)
    raise last_error


def build_signal_message(color, symbol, description):
    """Formato profesional: SEÑAL DE COMPRA/VENTA + nombre completo + par."""
    label = "POSIBLE SEÑAL DE COMPRA" if color == "🟢" else "POSIBLE SEÑAL DE VENTA"
    name = PAIR_NAMES.get(symbol, symbol)
    return f"{color} {label}\n{name} ({symbol})\n{description}"


def main():
    state = load_state()
    sent = set(state.get("sent", []))
    pairs_ok = 0

    # El estado se guarda SIEMPRE al salir, incluso si un envio a Telegram
    # falla a mitad: asi las alertas ya enviadas en esta ejecucion no se
    # repiten en la siguiente.
    try:
        for symbol, coin_id in PAIRS.items():
            try:
                prices = get_market_chart_btc(coin_id, days=365)
            except Exception as e:
                print(f"Aviso: no se pudo obtener {symbol} ({e})")
                continue
            pairs_ok += 1

            daily_closes = [p for _, p in prices]
            weekly_closes = group_last(prices, lambda dt: (dt.isocalendar()[0], dt.isocalendar()[1]))

            rsi_daily = compute_rsi(daily_closes)
            rsi_weekly = compute_rsi(weekly_closes)

            label_daily, color_daily = zone_info(rsi_daily)
            label_weekly, color_weekly = zone_info(rsi_weekly)

            div_daily, div_daily_price = detect_divergence(daily_closes, order=3, min_distance=5)
            div_weekly, div_weekly_price = detect_divergence(weekly_closes, order=2, min_distance=3)

            if label_daily is None and label_weekly is None and div_daily is None and div_weekly is None:
                rd = f"{rsi_daily:.0f}" if rsi_daily is not None else "N/A"
                rw = f"{rsi_weekly:.0f}" if rsi_weekly is not None else "N/A"
                print(f"{symbol}: sin señales (RSI diario {rd}, semanal {rw})")
                continue

            if label_daily:
                key = f"{symbol}:rsi_daily"
                if key not in sent:
                    desc = f"RSI diario en {label_daily} ({rsi_daily:.0f})"
                    msg = build_signal_message(color_daily, symbol, desc)
                    print(msg)
                    send_telegram(msg)
                    sent.add(key)
                else:
                    print(f"{symbol}: RSI diario en {label_daily} pero ya avisado hoy")

            if label_weekly:
                key = f"{symbol}:rsi_weekly"
                if key not in sent:
                    desc = f"RSI semanal en {label_weekly} ({rsi_weekly:.0f})"
                    msg = build_signal_message(color_weekly, symbol, desc)
                    print(msg)
                    send_telegram(msg)
                    sent.add(key)
                else:
                    print(f"{symbol}: RSI semanal en {label_weekly} pero ya avisado hoy")

            label_combo, color_combo = rsi_combo_info(rsi_daily, rsi_weekly)
            if label_combo:
                key = f"{symbol}:rsi_combo"
                if key not in sent:
                    desc = f"RSI diario y semanal en {label_combo} a la vez (diario {rsi_daily:.0f}, semanal {rsi_weekly:.0f})"
                    msg = build_signal_message(color_combo, symbol, desc)
                    print(msg)
                    send_telegram(msg)
                    sent.add(key)
                else:
                    print(f"{symbol}: RSI combinado en {label_combo} pero ya avisado hoy")

            div_daily_key = f"{symbol}:div_daily"
            if div_daily:
                if divergence_key_changed(state, div_daily_key, div_daily_price):
                    color = "🟢" if div_daily == "alcista" else "🔴"
                    desc = f"Divergencia {div_daily} en diario"
                    msg = build_signal_message(color, symbol, desc)
                    print(msg)
                    send_telegram(msg)
                    state["div_state"][div_daily_key] = div_daily_price
                else:
                    print(f"{symbol}: divergencia {div_daily} diaria, mismo extremo ya avisado")
            elif div_daily_key in state["div_state"]:
                del state["div_state"][div_daily_key]

            div_weekly_key = f"{symbol}:div_weekly"
            if div_weekly:
                if divergence_key_changed(state, div_weekly_key, div_weekly_price):
                    color = "🟢" if div_weekly == "alcista" else "🔴"
                    desc = f"Divergencia {div_weekly} en semanal"
                    msg = build_signal_message(color, symbol, desc)
                    print(msg)
                    send_telegram(msg)
                    state["div_state"][div_weekly_key] = div_weekly_price
                else:
                    print(f"{symbol}: divergencia {div_weekly} semanal, mismo extremo ya avisado")
            elif div_weekly_key in state["div_state"]:
                del state["div_state"][div_weekly_key]

    finally:
        state["sent"] = sorted(sent)
        save_state(state)

    # Un par suelto que falla solo se avisa en el log; si fallan TODOS (CoinGecko
    # caido, clave mala) el job acaba en rojo para que se vea en GitHub.
    if pairs_ok == 0:
        raise RuntimeError("No se pudo obtener ningún par de CoinGecko")


if __name__ == "__main__":
    main()
