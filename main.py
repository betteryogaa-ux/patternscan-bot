import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
import requests

TD_API_KEY = os.getenv("TD_KEY", "").strip()
TG_TOKEN = os.getenv("TG_TOKEN", "").strip()
TG_CHAT = os.getenv("TG_CHAT", "").strip()

OANDA_TOKEN = os.getenv("OANDA_TOKEN", "").strip()
OANDA_ACCOUNT = os.getenv("OANDA_ACCOUNT", "").strip()
TRADING_ENABLED = os.getenv("TRADING_ENABLED", "false").strip().lower() == "true"

RAW_ENTRY_TF = os.getenv("ENTRY_TF", "5m").strip()
PAIRS = [
    p.strip().upper()
    for p in os.getenv("SCAN_PAIRS", "EUR/USD,GBP/USD,USD/JPY,XAU/USD").split(",")
    if p.strip()
]
MAX_OPEN_TRADES = int(os.getenv("MAX_OPEN_TRADES", "3"))
JOURNAL_PATH = Path(os.getenv("JOURNAL_PATH", "trade_journal.json"))
REQUEST_DELAY = float(os.getenv("TD_REQUEST_DELAY", "8.5"))

TD_BASE_URL = "https://api.twelvedata.com/time_series"
OANDA_PRACTICE_URL = "https://api-fxpractice.oanda.com"

TF_TO_TD = {
    "1m": "1min",
    "1min": "1min",
    "5m": "5min",
    "5min": "5min",
    "15m": "15min",
    "15min": "15min",
    "30m": "30min",
    "30min": "30min",
    "1h": "1h",
    "1H": "1h",
    "4h": "4h",
    "4H": "4h",
}

_recent_request_times = []


def normalize_entry_tf(raw_tf):
    cleaned = raw_tf.strip().lower()
    if cleaned in ("1m", "1min"):
        return "1m"
    if cleaned in ("5m", "5min"):
        return "5m"
    return "5m"


def send_telegram(text):
    if not TG_TOKEN or not TG_CHAT:
        print("Telegram neconfigurat (lipsesc TG_TOKEN sau TG_CHAT).")
        return
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT, "text": text, "parse_mode": "HTML"},
            timeout=15,
        )
        if resp.status_code != 200:
            print(f"Eroare Telegram ({resp.status_code}): {resp.text}")
    except Exception as exc:
        print(f"Excepție Telegram: {exc}")


def pace_twelvedata_requests(max_per_minute=8):
    now = time.monotonic()
    while _recent_request_times and now - _recent_request_times[0] >= 60.0:
        _recent_request_times.pop(0)
    if len(_recent_request_times) >= max_per_minute:
        sleep_for = 60.5 - (now - _recent_request_times[0])
        if sleep_for > 0:
            print(f"Pauză {sleep_for:.1f}s pentru resetarea limitei de {max_per_minute} credite/minut...")
            time.sleep(sleep_for)
            now = time.monotonic()
            while _recent_request_times and now - _recent_request_times[0] >= 60.0:
                _recent_request_times.pop(0)
    if _recent_request_times and REQUEST_DELAY > 0:
        since_last = now - _recent_request_times[-1]
        if since_last < REQUEST_DELAY:
            time.sleep(REQUEST_DELAY - since_last)
    _recent_request_times.append(time.monotonic())


def fetch_candles(symbol, interval, outputsize=70):
    if not TD_API_KEY:
        raise RuntimeError("Lipsește TD_KEY din environment/secrets.")
    td_interval = TF_TO_TD.get(
        interval.strip(),
        TF_TO_TD.get(interval.strip().lower(), interval.strip()),
    )
    params = {
        "symbol": symbol,
        "interval": td_interval,
        "outputsize": outputsize,
        "apikey": TD_API_KEY,
        "format": "JSON",
    }

    for attempt in range(2):
        pace_twelvedata_requests(max_per_minute=8)
        resp = requests.get(TD_BASE_URL, params=params, timeout=20)
        data = resp.json()
        if "values" in data:
            candles = []
            for row in reversed(data["values"]):
                candles.append({
                    "datetime": row["datetime"],
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                })
            return candles

        msg = data.get("message", str(data))
        if "API credits" in msg and attempt == 0:
            print(f"Limită atinsă pe {symbol} [{td_interval}], aștept 61s și reîncerc...")
            time.sleep(61.0)
            _recent_request_times.clear()
            continue
        raise RuntimeError(f"Twelve Data {symbol} [{td_interval}]: {msg}")

    raise RuntimeError(f"Twelve Data {symbol} [{td_interval}]: eșec după reîncercare")


def ema(values, period):
    if len(values) < period:
        return [None] * len(values)
    k = 2.0 / (period + 1)
    out = [None] * (period - 1)
    sma = sum(values[:period]) / period
    out.append(sma)
    prev = sma
    for val in values[period:]:
        prev = val * k + prev * (1.0 - k)
        out.append(prev)
    return out


def atr(candles, period=14):
    if len(candles) < 2:
        return 0.0005
    trs = []
    for i in range(1, len(candles)):
        h = candles[i]["high"]
        l = candles[i]["low"]
        pc = candles[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    window = trs[-period:] if len(trs) >= period else trs
    return sum(window) / max(len(window), 1)


def find_swings(candles, lookback=2):
    highs = []
    lows = []
    for i in range(lookback, len(candles) - lookback):
        h = candles[i]["high"]
        l = candles[i]["low"]
        if all(h >= candles[j]["high"] for j in range(i - lookback, i + lookback + 1)) and any(
            h > candles[j]["high"] for j in range(i - lookback, i + lookback + 1) if j != i
        ):
            highs.append((i, h))
        if all(l <= candles[j]["low"] for j in range(i - lookback, i + lookback + 1)) and any(
            l < candles[j]["low"] for j in range(i - lookback, i + lookback + 1) if j != i
        ):
            lows.append((i, l))
    return highs, lows


def detect_structure(candles):
    closes = [c["close"] for c in candles]
    ema20 = ema(closes, 20)
    ema50 = ema(closes, 50)
    swing_highs, swing_lows = find_swings(candles, lookback=2)

    last_close = closes[-1]
    e20 = ema20[-1] if ema20[-1] is not None else last_close
    e50 = ema50[-1] if ema50[-1] is not None else last_close

    event = "NONE"
    bias = "NEUTRAL"

    if len(swing_highs) >= 2 and len(swing_lows) >= 2:
        prev_sh, last_sh = swing_highs[-2][1], swing_highs[-1][1]
        prev_sl, last_sl = swing_lows[-2][1], swing_lows[-1][1]

        if last_close > last_sh and last_sh >= prev_sh:
            event = "BOS_BULL"
            bias = "BULLISH"
        elif last_close > last_sh and last_sh < prev_sh:
            event = "CHOCH_BULL"
            bias = "BULLISH"
        elif last_close < last_sl and last_sl <= prev_sl:
            event = "BOS_BEAR"
            bias = "BEARISH"
        elif last_close < last_sl and last_sl > prev_sl:
            event = "CHOCH_BEAR"
            bias = "BEARISH"

    if bias == "NEUTRAL":
        if last_close > e20 and e20 >= e50:
            bias = "BULLISH"
        elif last_close < e20 and e20 <= e50:
            bias = "BEARISH"

    demand_zone = None
    supply_zone = None
    avg_body = sum(abs(c["close"] - c["open"]) for c in candles[-20:]) / max(len(candles[-20:]), 1)

    for i in range(2, len(candles) - 1):
        c_prev = candles[i - 1]
        c_imp = candles[i]
        body_imp = abs(c_imp["close"] - c_imp["open"])
        if c_imp["close"] > c_imp["open"] and body_imp >= 1.6 * avg_body:
            low_base = min(c_prev["low"], candles[i - 2]["low"])
            high_base = max(c_prev["high"], candles[i - 2]["high"])
            demand_zone = (low_base, min(high_base, c_imp["open"]))
        elif c_imp["close"] < c_imp["open"] and body_imp >= 1.6 * avg_body:
            low_base = min(c_prev["low"], candles[i - 2]["low"])
            high_base = max(c_prev["high"], candles[i - 2]["high"])
            supply_zone = (max(low_base, c_imp["close"]), high_base)

    resistance = swing_highs[-1][1] if swing_highs else max(c["high"] for c in candles[-15:])
    support = swing_lows[-1][1] if swing_lows else min(c["low"] for c in candles[-15:])

    recent_low = min(c["low"] for c in candles[-4:])
    recent_high = max(c["high"] for c in candles[-4:])
    flush_bull = recent_low < support and last_close > support
    flush_bear = recent_high > resistance and last_close < resistance

    base_slice = candles[-4:]
    base_range = max(c["high"] for c in base_slice) - min(c["low"] for c in base_slice)
    cur_atr = max(atr(candles), 1e-6)
    has_base = base_range <= 1.25 * cur_atr

    return {
        "bias": bias,
        "event": event,
        "ema20": e20,
        "ema50": e50,
        "support": support,
        "resistance": resistance,
        "demand_zone": demand_zone,
        "supply_zone": supply_zone,
        "flush_bull": flush_bull,
        "flush_bear": flush_bear,
        "has_base": has_base,
        "atr": cur_atr,
        "last_close": last_close,
        "swing_lows": swing_lows,
        "swing_highs": swing_highs,
    }


def evaluate_evc(c_1h, c_15m, c_entry, entry_tf):
    ctx_1h = detect_structure(c_1h)
    val_15m = detect_structure(c_15m)
    ent_tf = detect_structure(c_entry)

    last_c = c_entry[-1]
    entry_price = last_c["close"]
    cur_atr = max(ent_tf["atr"], 1e-6)

    near_demand_15m = False
    if val_15m["demand_zone"]:
        d_low, d_high = val_15m["demand_zone"]
        pad = 0.6 * val_15m["atr"]
        near_demand_15m = (d_low - pad) <= entry_price <= (d_high + pad)

    bull_ok = (
        ctx_1h["bias"] == "BULLISH"
        and val_15m["bias"] in ("BULLISH", "NEUTRAL")
        and (near_demand_15m or entry_price >= val_15m["ema50"] or val_15m["flush_bull"])
        and ent_tf["bias"] == "BULLISH"
        and (ent_tf["flush_bull"] or ent_tf["has_base"] or ent_tf["event"] in ("BOS_BULL", "CHOCH_BULL"))
    )

    near_supply_15m = False
    if val_15m["supply_zone"]:
        s_low, s_high = val_15m["supply_zone"]
        pad = 0.6 * val_15m["atr"]
        near_supply_15m = (s_low - pad) <= entry_price <= (s_high + pad)

    bear_ok = (
        ctx_1h["bias"] == "BEARISH"
        and val_15m["bias"] in ("BEARISH", "NEUTRAL")
        and (near_supply_15m or entry_price <= val_15m["ema50"] or val_15m["flush_bear"])
        and ent_tf["bias"] == "BEARISH"
        and (ent_tf["flush_bear"] or ent_tf["has_base"] or ent_tf["event"] in ("BOS_BEAR", "CHOCH_BEAR"))
    )

    if not bull_ok and not bear_ok:
        return None

    side = "BUY" if bull_ok else "SELL"
    swing_low_ref = ent_tf["swing_lows"][-1][1] if ent_tf["swing_lows"] else entry_price - 1.5 * cur_atr
    swing_high_ref = ent_tf["swing_highs"][-1][1] if ent_tf["swing_highs"] else entry_price + 1.5 * cur_atr

    if side == "BUY":
        sl = min(swing_low_ref, entry_price - 1.2 * cur_atr) - 0.25 * cur_atr
        risk = max(entry_price - sl, 1e-6)
        tp1 = entry_price + 1.5 * risk
        tp2 = entry_price + 2.5 * risk
        tp3 = entry_price + 3.5 * risk
    else:
        sl = max(swing_high_ref, entry_price + 1.2 * cur_atr) + 0.25 * cur_atr
        risk = max(sl - entry_price, 1e-6)
        tp1 = entry_price - 1.5 * risk
        tp2 = entry_price - 2.5 * risk
        tp3 = entry_price - 3.5 * risk

    return {
        "side": side,
        "entry_tf": entry_tf,
        "entry": entry_price,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "ctx_1h": ctx_1h,
        "val_15m": val_15m,
        "ent_tf": ent_tf,
    }


def to_oanda_instrument(symbol):
    return symbol.replace("/", "_").upper()


def format_price(symbol, price):
    if "XAU" in symbol:
        return f"{price:.2f}"
    if "JPY" in symbol:
        return f"{price:.3f}"
    return f"{price:.5f}"


def oanda_headers():
    return {
        "Authorization": f"Bearer {OANDA_TOKEN}",
        "Content-Type": "application/json",
    }


def get_open_oanda_trades():
    if not OANDA_TOKEN or not OANDA_ACCOUNT:
        return []
    url = f"{OANDA_PRACTICE_URL}/v3/accounts/{OANDA_ACCOUNT}/openTrades"
    resp = requests.get(url, headers=oanda_headers(), timeout=15)
    if resp.status_code != 200:
        print(f"Eroare citire openTrades OANDA ({resp.status_code}): {resp.text}")
        return []
    return resp.json().get("trades", [])


def place_oanda_demo_order(symbol, signal):
    if not TRADING_ENABLED:
        return "Observare doar (TRADING_ENABLED != true)"
    if not OANDA_TOKEN or not OANDA_ACCOUNT:
        return "Ordin demo NEPLASAT: lipsesc OANDA_TOKEN sau OANDA_ACCOUNT"

    open_trades = get_open_oanda_trades()
    instrument = to_oanda_instrument(symbol)

    if len(open_trades) >= MAX_OPEN_TRADES:
        return f"Ordin demo NEPLASAT: atins maximul de {MAX_OPEN_TRADES} poziții deschise"
    if any(t.get("instrument") == instrument for t in open_trades):
        return f"Ordin demo NEPLASAT: există deja o poziție deschisă pe {instrument}"

    units = 1 if "XAU" in symbol else 1000
    units = -abs(units) if signal["side"] == "SELL" else abs(units)

    decimals = 2 if "XAU" in symbol else (3 if "JPY" in symbol else 5)
    payload = {
        "order": {
            "instrument": instrument,
            "units": str(units),
            "type": "MARKET",
            "timeInForce": "FOK",
            "stopLossOnFill": {"price": f"{signal['sl']:.{decimals}f}"},
            "takeProfitOnFill": {"price": f"{signal['tp1']:.{decimals}f}"},
        }
    }

    url = f"{OANDA_PRACTICE_URL}/v3/accounts/{OANDA_ACCOUNT}/orders"
    resp = requests.post(url, headers=oanda_headers(), json=payload, timeout=15)
    if resp.status_code in (200, 201):
        return f"Ordin demo plasat ({instrument}, {units} unități, TP1)"
    return f"Ordin demo NEPLASAT ({resp.status_code}): {resp.text}"


def append_journal(entry):
    history = []
    if JOURNAL_PATH.exists():
        try:
            history = json.loads(JOURNAL_PATH.read_text(encoding="utf-8"))
        except Exception:
            history = []
    history.append(entry)
    JOURNAL_PATH.write_text(json.dumps(history, indent=2, ensure_ascii=False), encoding="utf-8")


def main():
    entry_tf = normalize_entry_tf(RAW_ENTRY_TF)
    print(f"Pornire scanner EVC (1h -> 15m -> {entry_tf} Entry) | TRADING_ENABLED={TRADING_ENABLED}")

    for symbol in PAIRS:
        try:
            c_1h = fetch_candles(symbol, "1h", outputsize=70)
            c_15m = fetch_candles(symbol, "15m", outputsize=70)
            c_ent = fetch_candles(symbol, entry_tf, outputsize=70)

            sig = evaluate_evc(c_1h, c_15m, c_ent, entry_tf)
            if not sig:
                print(f"{symbol}: WAIT (fără aliniere completă EVC pe 1h/15m/{entry_tf})")
                continue

            order_status = place_oanda_demo_order(symbol, sig)
            now_iso = datetime.now(timezone.utc).isoformat()

            record = {
                "timestamp": now_iso,
                "symbol": symbol,
                "side": sig["side"],
                "entry_tf": entry_tf,
                "entry": sig["entry"],
                "sl": sig["sl"],
                "tp1": sig["tp1"],
                "tp2": sig["tp2"],
                "tp3": sig["tp3"],
                "context_1h_bias": sig["ctx_1h"]["bias"],
                "context_1h_event": sig["ctx_1h"]["event"],
                "validation_15m_bias": sig["val_15m"]["bias"],
                "entry_event": sig["ent_tf"]["event"],
                "flush": sig["ent_tf"]["flush_bull"] if sig["side"] == "BUY" else sig["ent_tf"]["flush_bear"],
                "base_stage1": sig["ent_tf"]["has_base"],
                "order_status": order_status,
                "outcome": "OPEN",
                "note": "",
            }
            append_journal(record)

            msg = (
                f"<b>{symbol}</b> — <b>{sig['side']}</b> (EVC | Entry {entry_tf})\n"
                f"1H Context: <code>{sig['ctx_1h']['bias']}</code> ({sig['ctx_1h']['event']})\n"
                f"15M Validation: <code>{sig['val_15m']['bias']}</code>\n"
                f"Entry: <code>{format_price(symbol, sig['entry'])}</code>\n"
                f"SL: <code>{format_price(symbol, sig['sl'])}</code>\n"
                f"TP1: <code>{format_price(symbol, sig['tp1'])}</code> | "
                f"TP2: <code>{format_price(symbol, sig['tp2'])}</code> | "
                f"TP3: <code>{format_price(symbol, sig['tp3'])}</code>\n"
                f"Demo: <i>{order_status}</i>"
            )
            send_telegram(msg)
            print(f"{symbol}: {sig['side']} emis -> {order_status}")

        except Exception as exc:
            print(f"Eroare pe {symbol}: {exc}")


if __name__ == "__main__":
    main()
