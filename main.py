import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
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


def normalize_entry_tf(raw_tf: str) -> str:
    cleaned = raw_tf.strip().lower()
    if cleaned in ("1m", "1min"):
        return "1m"
    if cleaned in ("5m", "5min"):
        return "5m"
    return "5m"


def send_telegram(text: str) -> None:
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


def fetch_candles(symbol: str, interval: str, outputsize: int = 80) -> List[Dict[str, float]]:
    if not TD_API_KEY:
        raise RuntimeError("Lipsește TD_KEY din environment/secrets.")
    td_interval = TF_TO_TD.get(interval.strip(), TF_TO_TD.get(interval.strip().lower(), interval.strip()))
    params = {
        "symbol": symbol,
        "interval": td_interval,
        "outputsize": outputsize,
        "apikey": TD_API_KEY,
        "format": "JSON",
    }
    resp = requests.get(TD_BASE_URL, params=params, timeout=20)
    data = resp.json()
    if "values" not in data:
        msg = data.get("message", str(data))
        raise RuntimeError(f"Twelve Data {symbol} [{td_interval}]: {msg}")

    candles: List[Dict[str, float]] = []
    for row in reversed(data["values"]):
        candles.append(
            {
                "datetime": row["datetime"],
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
            }
        )
    return candles


def ema(values: List[float], period: int) -> List[Optional[float]]:
    if len(values) < period:
        return [None] * len(values)
    k = 2.0 / (period + 1)
    out: List[Optional[float]] = [None] * (period - 1)
    sma = sum(values[:period]) / period
    out.append(sma)
    prev = sma
    for val in values[period:]:
        prev = val * k + prev * (1.0 - k)
        out.append(prev)
    return out


def atr(candles: List[Dict[str, float]], period: int = 14) -> float:
    if len(candles) < 2:
        return 0.0005
    trs: List[float] = []
    for i in range(1, len(candles)):
        h = candles[i]["high"]
        l = candles[i]["low"]
        pc = candles[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    window = trs[-period:] if len(trs) >= period else trs
    return sum(window) / max(len(window), 1)


def find_swings(
    candles: List[Dict[str, float]], lookback: int = 2
) -> Tuple[List[Tuple[int, float]], List[Tuple[int, float]]]:
    highs: List[Tuple[int, float]] = []
    lows: List[Tuple[int, float]] = []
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


def detect_structure(candles: List
