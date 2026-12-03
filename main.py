import json
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import requests

# ---------------------------------------------------------------------------
# Configurații generale & logging
# ---------------------------------------------------------------------------
TIMEZONE = os.environ.get("TIMEZONE", "Europe/Bucharest")
SYMBOL = "XAU/USD"
CONFIG_FILE = Path("config.json")
JOURNAL_FILE = Path("trade_journal.json")
MATCH_WINDOW_MINUTES = int(os.environ.get("MATCH_WINDOW_MINUTES", "15"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("evc_bot")


def now_local() -> datetime:
    """Returnează data și ora curentă în fusul orar configurat (ex. Europe/Bucharest)."""
    try:
        return datetime.now(ZoneInfo(TIMEZONE))
    except Exception as exc:
        logger.warning("Fus orar invalid '%s' (%s), revin la Europe/Bucharest.", TIMEZONE, exc)
        return datetime.now(ZoneInfo("Europe/Bucharest"))


# ---------------------------------------------------------------------------
# Încărcare / salvare configurare și jurnal
# ---------------------------------------------------------------------------
def load_config(path: Path = CONFIG_FILE) -> Dict[str, Any]:
    """Citește și validează config.json la fiecare rulare."""
    default_config: Dict[str, Any] = {
        "active_strategy": "opentime",
        "account_balance": 10000.0,
        "risk_percent": 1.0,
        "pip_size": 0.10,
        "sl_pips": 30,
        "tp_pips": 60,
        "strategies": {
            "opentime": {
                "enabled": True,
                "short_hour": 18,
                "short_minute": 45,
                "close_hour": 20,
                "close_minute": 45,
                "window_minutes": MATCH_WINDOW_MINUTES,
            },
            "sweep": {
                "enabled": False,
            },
        },
    }

    if not path.exists():
        logger.warning("Fișierul %s lipsește. Folosesc configurația implicită.", path)
        return default_config

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Structura config.json trebuie să fie un obiect JSON.")

        merged = {**default_config, **raw}
        strategies = {**default_config["strategies"]}
        if isinstance(raw.get("strategies"), dict):
            for key, val in raw["strategies"].items():
                if isinstance(val, dict):
                    strategies[key] = {**strategies.get(key, {}), **val}
        merged["strategies"] = strategies
        return merged
    except Exception as exc:
        logger.error("Eroare la citirea %s: %s. Folosesc configurația implicită.", path, exc)
        return default_config


def load_journal(path: Path = JOURNAL_FILE) -> Dict[str, Any]:
    """Încarcă trade_journal.json și îl repară ușor dacă este corupt sau lipsă."""
    default_journal: Dict[str, Any] = {
        "trades": [],
        "run_logs": [],
    }

    if not path.exists():
        return default_journal

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return {"trades": data, "run_logs": []}
        if isinstance(data, dict):
            data.setdefault("trades", [])
            data.setdefault("run_logs", [])
            if not isinstance(data["trades"], list):
                data["trades"] = []
            if not isinstance(data["run_logs"], list):
                data["run_logs"] = []
            return data
        raise ValueError("Format neașteptat în trade_journal.json")
    except Exception as exc:
        logger.error("Eroare la citirea %s: %s. Inițializez un jurnal nou.", path, exc)
        return default_journal


def save_journal(journal: Dict[str, Any], path: Path = JOURNAL_FILE) -> None:
    """Salvează trade_journal.json pe disc."""
    try:
        path.write_text(json.dumps(journal, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception as exc:
        logger.error("Nu am putut salva %s: %s", path, exc)


def append_run_log(
    journal: Dict[str, Any],
    strategy_name: str,
    run_dt: datetime,
    status: str,
    details: str = "",
) -> None:
    """Adaugă o înregistrare de rulare în trade_journal.json."""
    entry = {
        "timestamp": run_dt.isoformat(),
        "date": run_dt.strftime("%Y-%m-%d"),
        "timezone": TIMEZONE,
        "symbol": SYMBOL,
        "strategy": strategy_name,
        "status": status,
        "details": details,
    }
    journal.setdefault("run_logs", []).append(entry)


def has_event_today(
    journal: Dict[str, Any],
    date_str: str,
    event_type: str,
    strategy_name: str = "opentime",
) -> bool:
    """Verifică dacă există deja un eveniment (ex. OPEN sau CLOSE) în ziua respectivă."""
    trades: List[Dict[str, Any]] = journal.get("trades", [])
    for trade in trades:
        if not isinstance(trade, dict):
            continue
        same_date = trade.get("date") == date_str or str(trade.get("timestamp", "")).startswith(date_str)
        same_strategy = trade.get("strategy", "opentime") == strategy_name
        ev = trade.get("event")
        matches_event = (ev == event_type) or (event_type == "OPEN" and ev in {None, "SIGNAL"})
        if same_date and same_strategy and matches_event:
            return True
    return False


def is_within_window(run_dt: datetime, target_hour: int, target_minute: int, window_minutes: int) -> bool:
    """Returnează True dacă ora curentă este în intervalul [target, target + window_minutes]."""
    start_dt = run_dt.replace(hour=target_hour, minute=target_minute, second=0, microsecond=0)
    end_dt = start_dt + timedelta(minutes=max(0, window_minutes))
    return start_dt <= run_dt <= end_dt


# ---------------------------------------------------------------------------
# Preț curent XAU/USD & calcul lot
# ---------------------------------------------------------------------------
def fetch_xauusd_price() -> Optional[float]:
    """Obține prețul curent pentru XAU/USD de pe Twelve Data sau din XAUUSD_PRICE."""
    api_key = os.environ.get("TWELVE_DATA_API_KEY", "").strip()
    override_price = os.environ.get("XAUUSD_PRICE", "").strip()

    if override_price:
        try:
            price = float(override_price)
            logger.info("Folosesc prețul XAUUSD din XAUUSD_PRICE: %.2f", price)
            return price
        except ValueError:
            logger.warning("Valoare invalidă în XAUUSD_PRICE: '%s'", override_price)

    if not api_key:
        logger.warning("TWELVE_DATA_API_KEY nu este setată; nu pot prelua prețul live.")
        return None

    url = "https://api.twelvedata.com/price"
    params = {"symbol": SYMBOL, "apikey": api_key}

    try:
        response = requests.get(url, params=params, timeout=15)
        response.raise_for_status()
        payload = response.json()
        if "price" in payload:
            price = float(payload["price"])
            logger.info("Preț XAU/USD preluat de pe Twelve Data: %.2f", price)
            return price
        logger.error("Răspuns neașteptat de la Twelve Data: %s", payload)
        return None
    except requests.RequestException as exc:
        logger.error("Eroare de rețea la preluarea prețului XAU/USD: %s", exc)
        return None
    except (ValueError, TypeError) as exc:
        logger.error("Eroare la parsarea prețului XAU/USD: %s", exc)
        return None


def calculate_lot_size(balance: float, risk_percent: float, sl_pips: float, pip_size: float) -> float:
    """Calculează lotul recomandat pentru un risc procentual din balanță pe XAU/USD."""
    if balance <= 0 or risk_percent <= 0 or sl_pips <= 0 or pip_size <= 0:
        return 0.01

    risk_amount = balance * (risk_percent / 100.0)
    pip_value_per_lot = 100.0 * pip_size
    raw_lot = risk_amount / (sl_pips * pip_value_per_lot)
    return max(0.01, round(raw_lot, 2))


# ---------------------------------------------------------------------------
# Trimitere alerte Telegram (Markdown)
# ---------------------------------------------------------------------------
def send_telegram(message: str) -> bool:
    """Trimite un mesaj formatat Markdown pe Telegram folosind TG_TOKEN și TG_CHAT_ID."""
    token = os.environ.get("TG_TOKEN", "").strip()
    chat_id = os.environ.get("TG_CHAT_ID", "").strip()

    if not token or not chat_id:
        logger.warning("TG_TOKEN sau TG_CHAT_ID lipsesc; mesajul Telegram nu a fost trimis.")
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": message,
        "parse_mode": "Markdown",
    }

    try:
        resp = requests.post(url, json=payload, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        if data.get("ok"):
            logger.info("Mesaj Telegram trimis cu succes.")
            return True
        logger.error("Telegram API a returnat ok=false: %s", data)
        return False
    except requests.RequestException as exc:
        logger.error("Eroare de rețea la trimiterea mesajului Telegram: %s", exc)
        return False
    except Exception as exc:
        logger.error("Eroare neașteptată la trimiterea pe Telegram: %s", exc)
        return False


def format_alert_message(
    strategy: str,
    direction: str,
    entry: str,
    sl: str,
    tp: str,
    lot: str,
    validity: str,
    note: str = "",
) -> str:
    """Formatează mesajul Telegram conform câmpurilor cerute."""
    lines = [
        f"*Strategie:* {strategy}",
        f"*Direcție:* {direction}",
        f"*Entry:* {entry}",
        f"*SL:* {sl}",
        f"*TP:* {tp}",
        f"*Lot:* {lot}",
        f"*Validitate:* {validity}",
    ]
    if note:
        lines.append(f"_Notă:_ {note}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Strategia 1: OpenTime Short
# ---------------------------------------------------------------------------
def run_opentime_strategy(config: Dict[str, Any], journal: Dict[str, Any], run_dt: datetime) -> str:
    """
    Execută automat strategia OpenTime Short pe XAU/USD pe bază de fereastră orară:
    - În fereastra de intrare (implicit [short_time, short_time + window_minutes]) -> semnal SHORT.
    - În fereastra de închidere (implicit [close_time, close_time + window_minutes]) -> alertă CLOSE.
    - Nu deschide două poziții în aceeași zi și nu trimite două alerte CLOSE în aceeași zi.
    """
    strat_cfg = config.get("strategies", {}).get("opentime", {})
    if not strat_cfg.get("enabled", False):
        logger.info("Strategia 'opentime' este oprită (enabled: false).")
        return "disabled"

    short_hour = int(strat_cfg.get("short_hour", 18))
    short_minute = int(strat_cfg.get("short_minute", 45))
    close_hour = int(strat_cfg.get("close_hour", 20))
    close_minute = int(strat_cfg.get("close_minute", 45))
    window_minutes = int(strat_cfg.get("window_minutes", MATCH_WINDOW_MINUTES))

    date_str = run_dt.strftime("%Y-%m-%d")
    balance = float(config.get("account_balance", 10000.0))
    risk_percent = float(config.get("risk_percent", 1.0))
    pip_size = float(config.get("pip_size", 0.10))
    sl_pips = float(config.get("sl_pips", 30))
    tp_pips = float(config.get("tp_pips", 60))

    # 1. Fereastra de deschidere SHORT
    if is_within_window(run_dt, short_hour, short_minute, window_minutes):
        if has_event_today(journal, date_str, event_type="OPEN", strategy_name="opentime"):
            msg = f"Există deja o poziție OpenTime deschisă pe data de {date_str}."
            logger.info(msg)
            return "skipped_duplicate_day"

        entry_price = fetch_xauusd_price()
        if entry_price is None:
            logger.error("Nu s-a putut deschide semnalul OpenTime: prețul XAU/USD indisponibil.")
            return "price_unavailable"

        sl_price = round(entry_price + sl_pips * pip_size, 2)
        tp_price = round(entry_price - tp_pips * pip_size, 2)
        lot_size = calculate_lot_size(balance, risk_percent, sl_pips, pip_size)
        validity = f"Până la {close_hour:02d}:{close_minute:02d} ({TIMEZONE})"

        alert = format_alert_message(
            strategy="OpenTime Short",
            direction="SHORT",
            entry=f"{entry_price:.2f}",
            sl=f"{sl_price:.2f}",
            tp=f"{tp_price:.2f}",
            lot=f"{lot_size:.2f}",
            validity=validity,
            note=f"Risc {risk_percent:.1f}% din {balance:.0f} ({SYMBOL})",
        )
        sent = send_telegram(alert)

        journal.setdefault("trades", []).append(
            {
                "date": date_str,
                "timestamp": run_dt.isoformat(),
                "symbol": SYMBOL,
                "strategy": "opentime",
                "event": "OPEN",
                "direction": "SHORT",
                "entry": entry_price,
                "sl": sl_price,
                "tp": tp_price,
                "lot": lot_size,
                "validity": validity,
                "telegram_sent": sent,
            }
        )
        return "short_signal_sent" if sent else "short_signal_logged_no_tg"

    # 2. Fereastra de închidere poziție
    if is_within_window(run_dt, close_hour, close_minute, window_minutes):
        if has_event_today(journal, date_str, event_type="CLOSE", strategy_name="opentime"):
            msg = f"Alerta de închidere OpenTime a fost deja trimisă pe data de {date_str}."
            logger.info(msg)
            return "close_already_sent_today"

        current_price = fetch_xauusd_price()
        entry_display = f"{current_price:.2f}" if current_price is not None else "N/A"
        alert = format_alert_message(
            strategy="OpenTime Short",
            direction="CLOSE SHORT",
            entry=entry_display,
            sl="-",
            tp="-",
            lot="-",
            validity=f"Închidere programată la {close_hour:02d}:{close_minute:02d} ({TIMEZONE})",
            note="Verifică și închide poziția manual dacă este încă activă.",
        )
        sent = send_telegram(alert)

        journal.setdefault("trades", []).append(
            {
                "date": date_str,
                "timestamp": run_dt.isoformat(),
                "symbol": SYMBOL,
                "strategy": "opentime",
                "event": "CLOSE",
                "direction": "CLOSE SHORT",
                "close_price": current_price,
                "telegram_sent": sent,
            }
        )
        return "close_alert_sent" if sent else "close_alert_logged_no_tg"

    logger.info(
        "OpenTime activă | Ora curentă (%02d:%02d) în afara ferestrelor [%02d:%02d..+%d min] și [%02d:%02d..+%d min].",
        run_dt.hour,
        run_dt.minute,
        short_hour,
        short_minute,
        window_minutes,
        close_hour,
        close_minute,
        window_minutes,
    )
    return "waiting_schedule"


# ---------------------------------------------------------------------------
# Strategia 2: Sweep (schelet)
# ---------------------------------------------------------------------------
def run_sweep_strategy(config: Dict[str, Any], journal: Dict[str, Any], run_dt: datetime) -> str:
    """Schelet pentru strategia Sweep pe XAU/USD."""
    strat_cfg = config.get("strategies", {}).get("sweep", {})
    if not strat_cfg.get("enabled", False):
        logger.info("Sweep strategy: disabled")
        return "disabled"

    logger.info("Sweep strategy: enabled (schelet neimplementat încă).")
    return "not_implemented"


# ---------------------------------------------------------------------------
# Punct de intrare principal
# ---------------------------------------------------------------------------
def main() -> None:
    run_dt = now_local()
    config = load_config(CONFIG_FILE)
    journal = load_journal(JOURNAL_FILE)

    active_strategy = str(config.get("active_strategy", "opentime")).strip().lower()
    strategies_cfg = config.get("strategies", {})

    logger.info(
        "Pornire rulare | Symbol: %s | Active strategy: %s | Ora (%s): %s",
        SYMBOL,
        active_strategy,
        TIMEZONE,
        run_dt.strftime("%Y-%m-%d %H:%M:%S"),
    )

    execution_status = "idle"
    execution_details = ""

    try:
        strat_entry = strategies_cfg.get(active_strategy)
        if not isinstance(strat_entry, dict) or not strat_entry.get("enabled", False):
            msg = f"Strategia '{active_strategy}' nu este activată (enabled: false)."
            logger.info(msg)
            execution_status = "disabled"
            execution_details = msg
        elif active_strategy == "opentime":
            execution_status = run_opentime_strategy(config, journal, run_dt)
            execution_details = f"OpenTime executed with status={execution_status}"
        elif active_strategy == "sweep":
            execution_status = run_sweep_strategy(config, journal, run_dt)
            execution_details = f"Sweep executed with status={execution_status}"
        else:
            msg = f"Strategie necunoscută în config.json: '{active_strategy}'"
            logger.warning(msg)
            execution_status = "unknown_strategy"
            execution_details = msg
    except Exception as exc:
        logger.exception("Eroare critică în timpul execuției strategiei '%s': %s", active_strategy, exc)
        execution_status = "error"
        execution_details = str(exc)
    finally:
        append_run_log(
            journal=journal,
            strategy_name=active_strategy,
            run_dt=run_dt,
            status=execution_status,
            details=execution_details,
        )
        save_journal(journal, JOURNAL_FILE)


if __name__ == "__main__":
    main()
