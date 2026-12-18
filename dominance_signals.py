#!/usr/bin/env python3
# dominance_signals.py
import os
import json
import time
import urllib.request
import urllib.parse
from datetime import datetime, timezone

# Logica comun con alt_signals.py (RSI, divergencias, estado, Telegram): vive
# en un solo sitio para que un arreglo valga para los dos. zone_info se queda
# aqui porque usa los umbrales propios de este modulo.
from alt_signals import (
    cg_headers, compute_rsi, detect_divergence, load_state, save_state,
    divergence_key_changed, send_telegram, write_text_atomic,
)

GLOBAL_URL = "https://api.coingecko.com/api/v3/global"
MARKETS_URL = "https://api.coingecko.com/api/v3/coins/markets"

HISTORY_FILE = "dominance_history.json"
STATE_FILE = "dominance_alerted.json"
RATIO_HISTORY_FILE = "usdtd_btcd_ratio_history.json"
RATIO_STATE_FILE = "usdtd_btcd_ratio_alerted.json"

RSI_OVERBOUGHT = 75
RSI_OVERSOLD = 25

# Umbrales de fiabilidad: minimo de puntos antes de empezar a avisar de
# cada tipo de señal. No son los minimos matematicos del calculo (esos son
# mas bajos), son un margen extra para que el dato tenga sentido real.
MIN_DAILY_FOR_RSI = 30
MIN_DAILY_FOR_DIVERGENCE = 90
MIN_WEEKLY_FOR_RSI = 20
MIN_WEEKLY_FOR_DIVERGENCE = 30


def get_dominance_data(retries=3, retry_delay=10):
    """
    Calcula la dominancia actual de USDT y de BTC. La de BTC viene gratis
    en la misma respuesta de /global (campo market_cap_percentage.btc),
    asi que no hace falta ninguna llamada extra a la API para tenerla.
    Devuelve (usdt_dominance, btc_dominance). Reintenta ante fallos de red.
    """
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            req_global = urllib.request.Request(GLOBAL_URL, headers=cg_headers())
            with urllib.request.urlopen(req_global, timeout=15) as r:
                global_data = json.loads(r.read().decode())
            total_market_cap = global_data["data"]["total_market_cap"]["usd"]
            btc_dominance = global_data["data"]["market_cap_percentage"]["btc"]

            params = urllib.parse.urlencode({"vs_currency": "usd", "ids": "tether"})
            req_markets = urllib.request.Request(f"{MARKETS_URL}?{params}", headers=cg_headers())
            with urllib.request.urlopen(req_markets, timeout=15) as r:
                markets_data = json.loads(r.read().decode())
            usdt_market_cap = markets_data[0]["market_cap"]

            usdt_dominance = (usdt_market_cap / total_market_cap) * 100
            return usdt_dominance, btc_dominance
        except Exception as e:
            last_error = e
            print(f"Aviso: fallo al calcular dominancia (intento {attempt}/{retries}): {e}")
            if attempt < retries:
                time.sleep(retry_delay)

    raise last_error


def read_history(path=HISTORY_FILE):
    """
    Devuelve una lista de (fecha, valor) en orden cronologico. Este historico
    se construye dia a dia y no se puede reconstruir, asi que si el archivo
    esta corrupto NO se descarta en silencio: se para con un mensaje claro
    (se puede recuperar la version anterior del historial de git).
    """
    if not os.path.exists(path):
        return []
    try:
        with open(path) as f:
            data = json.load(f)
        return [(entry["date"], entry["value"]) for entry in data]
    except (ValueError, KeyError, TypeError) as e:
        raise RuntimeError(
            f"El histórico {path} está corrupto ({type(e).__name__}: {e}). "
            "No lo sobrescribo: restaura la última versión buena desde el historial de git."
        ) from e


def append_history(value, path=HISTORY_FILE):
    """Guarda el dato de hoy si no se habia guardado ya."""
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    history = read_history(path)
    existing_dates = {h[0] for h in history}
    if today_str in existing_dates:
        return False

    history.append((today_str, value))
    data = [{"date": d, "value": v} for d, v in history]
    write_text_atomic(path, json.dumps(data, indent=0))
    return True


def weekly_from_daily(history):
    """
    Agrupa la serie diaria en semanal, quedandose con el ultimo valor
    disponible de cada semana ISO (mismo criterio que group_last en los
    otros bots).
    """
    groups = {}
    order = []
    for date_str, value in history:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
        key = dt.isocalendar()[:2]  # (año ISO, semana ISO)
        if key not in groups:
            order.append(key)
        groups[key] = value
    return [groups[k] for k in order]


def zone_info(rsi):
    if rsi is None:
        return None, None
    if rsi >= RSI_OVERBOUGHT:
        return "sobrecompra", "🔴"
    if rsi <= RSI_OVERSOLD:
        return "sobreventa", "🟢"
    return None, None


def build_dominance_message(action_color, title, description):
    """
    Mensaje orientado a la accion sobre BTC/mercado, no al valor bruto de
    la metrica. La logica esta invertida a proposito: cuando la metrica
    esta en sobrecompra o a punto de girar a la baja, es alcista para BTC
    (posible compra); cuando esta en sobreventa o a punto de girar al
    alza, es bajista para BTC (posible venta). Sirve tanto para USDT.D
    como para el ratio USDT.D/BTC.D, pasando el 'title' adecuado.
    """
    label = "POSIBLE SEÑAL DE COMPRA BTC" if action_color == "🟢" else "POSIBLE SEÑAL DE VENTA BTC"
    return f"{action_color} {label}\n{title}\n{description}"


def process_metric(metric_name, key_prefix, msg_title, daily_values, weekly_values, state, sent):
    """
    Aplica RSI diario/semanal y divergencia diario/semanal sobre una serie
    de valores, con la misma logica invertida orientada a BTC (sobrecompra
    / divergencia bajista de la metrica = alcista para BTC). Generico para
    poder reutilizarlo tanto con USDT.D como con el ratio USDT.D/BTC.D.
    """
    # --- RSI diario ---
    if len(daily_values) >= MIN_DAILY_FOR_RSI:
        rsi_daily = compute_rsi(daily_values)
        label, _ = zone_info(rsi_daily)
        if label:
            action_color = "🟢" if label == "sobrecompra" else "🔴"
            key = f"{key_prefix}:rsi_daily"
            if key not in sent:
                desc = f"RSI diario en {label} ({rsi_daily:.2f})"
                msg = build_dominance_message(action_color, msg_title, desc)
                print(msg)
                send_telegram(msg)
                sent.add(key)
            else:
                print(f"{metric_name}: RSI diario en {label} pero ya avisado hoy")
        else:
            print(f"{metric_name}: RSI diario {rsi_daily:.2f} (sin señal)")
    else:
        print(f"{metric_name}: RSI diario acumulando histórico ({len(daily_values)}/{MIN_DAILY_FOR_RSI} días)")

    # --- RSI semanal ---
    if len(weekly_values) >= MIN_WEEKLY_FOR_RSI:
        rsi_weekly = compute_rsi(weekly_values)
        label, _ = zone_info(rsi_weekly)
        if label:
            action_color = "🟢" if label == "sobrecompra" else "🔴"
            key = f"{key_prefix}:rsi_weekly"
            if key not in sent:
                desc = f"RSI semanal en {label} ({rsi_weekly:.2f})"
                msg = build_dominance_message(action_color, msg_title, desc)
                print(msg)
                send_telegram(msg)
                sent.add(key)
            else:
                print(f"{metric_name}: RSI semanal en {label} pero ya avisado hoy")
        else:
            print(f"{metric_name}: RSI semanal {rsi_weekly:.2f} (sin señal)")
    else:
        print(f"{metric_name}: RSI semanal acumulando histórico ({len(weekly_values)}/{MIN_WEEKLY_FOR_RSI} semanas)")

    # --- Divergencia diaria ---
    if len(daily_values) >= MIN_DAILY_FOR_DIVERGENCE:
        div_daily, div_daily_price = detect_divergence(daily_values, order=3, min_distance=5)
        key = f"{key_prefix}:div_daily"
        if div_daily:
            if divergence_key_changed(state, key, div_daily_price):
                action_color = "🟢" if div_daily == "bajista" else "🔴"
                desc = f"Divergencia {div_daily} en diario"
                msg = build_dominance_message(action_color, msg_title, desc)
                print(msg)
                send_telegram(msg)
                state["div_state"][key] = div_daily_price
            else:
                print(f"{metric_name}: divergencia {div_daily} diaria, mismo extremo ya avisado")
        elif key in state["div_state"]:
            del state["div_state"][key]
    else:
        print(f"{metric_name}: divergencia diaria acumulando histórico ({len(daily_values)}/{MIN_DAILY_FOR_DIVERGENCE} días)")

    # --- Divergencia semanal ---
    if len(weekly_values) >= MIN_WEEKLY_FOR_DIVERGENCE:
        div_weekly, div_weekly_price = detect_divergence(weekly_values, order=2, min_distance=3)
        key = f"{key_prefix}:div_weekly"
        if div_weekly:
            if divergence_key_changed(state, key, div_weekly_price):
                action_color = "🟢" if div_weekly == "bajista" else "🔴"
                desc = f"Divergencia {div_weekly} en semanal"
                msg = build_dominance_message(action_color, msg_title, desc)
                print(msg)
                send_telegram(msg)
                state["div_state"][key] = div_weekly_price
            else:
                print(f"{metric_name}: divergencia {div_weekly} semanal, mismo extremo ya avisado")
        elif key in state["div_state"]:
            del state["div_state"][key]
    else:
        print(f"{metric_name}: divergencia semanal acumulando histórico ({len(weekly_values)}/{MIN_WEEKLY_FOR_DIVERGENCE} semanas)")


def run_metric(metric_name, key_prefix, msg_title, history_path, state_path):
    """
    Lee el historico de una metrica y aplica sus señales. El estado se guarda
    siempre al salir, aunque un envio a Telegram falle a mitad, para que las
    alertas ya enviadas no se repitan en la siguiente ejecucion.
    """
    history = read_history(path=history_path)
    daily = [v for _, v in history]
    weekly = weekly_from_daily(history)
    print(f"{metric_name} histórico: {len(daily)} días / {len(weekly)} semanas")

    state = load_state(path=state_path)
    sent = set(state.get("sent", []))
    try:
        process_metric(metric_name, key_prefix, msg_title, daily, weekly, state, sent)
    finally:
        state["sent"] = sorted(sent)
        save_state(state, path=state_path)


def main():
    usdt_dominance, btc_dominance = get_dominance_data()
    ratio = usdt_dominance / btc_dominance
    print(f"USDT.D hoy: {usdt_dominance:.2f}% | BTC.D hoy: {btc_dominance:.2f}% | Ratio USDT.D/BTC.D: {ratio:.4f}")

    # Las dos metricas son independientes, tambien al guardar el punto de hoy:
    # si el historico de una esta corrupto, el de la otra se sigue guardando
    # (cada dia perdido no se puede reconstruir) y el job termina en rojo.
    failures = []
    for name, value, path in (
        ("USDT.D", usdt_dominance, HISTORY_FILE),
        ("Ratio USDT.D/BTC.D", ratio, RATIO_HISTORY_FILE),
    ):
        try:
            is_new = append_history(value, path=path)
            print(f"{name}: guardado punto de hoy" if is_new else f"{name}: ya existia punto para hoy")
        except Exception as e:
            print(f"ERROR al guardar el punto de {name}: {type(e).__name__}: {e}")
            failures.append(name)

    for name, prefix, title, hist, state in (
        ("USDT.D", "usdtd", "USDT Dominance (USDT.D)", HISTORY_FILE, STATE_FILE),
        ("Ratio USDT.D/BTC.D", "ratio", "USDT.D / BTC.D", RATIO_HISTORY_FILE, RATIO_STATE_FILE),
    ):
        if name in failures:
            continue  # su historico no se pudo leer/guardar: ya esta contado como fallo
        try:
            run_metric(name, prefix, title, hist, state)
        except Exception as e:
            print(f"ERROR en {name}: {type(e).__name__}: {e}")
            failures.append(name)
    if failures:
        raise RuntimeError(f"Fallaron: {', '.join(failures)}")


if __name__ == "__main__":
    main()
