import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict
import requests

STATS_FILE = Path("daily/daily_stats.json")


def load_daily_stats(now_utc: datetime) -> Dict[str, Any]:
    today = now_utc.strftime("%Y-%m-%d")
    empty = {"date": today, "runs": 0, "signals": 0, "waits": {}, "sent": False}
    if not STATS_FILE.exists():
        return empty
    try:
        data = json.loads(STATS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("date") == today else empty
    except Exception:
        return empty


def save_daily_stats(stats: Dict[str, Any]) -> None:
    STATS_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATS_FILE.write_text(json.dumps(stats, indent=2), encoding="utf-8")


def record_outcome(stats: Dict[str, Any], pair: str, is_signal: bool) -> None:
    if is_signal:
        stats["signals"] = stats.get("signals", 0) + 1
    else:
        waits = stats.setdefault("waits", {})
        waits[pair] = waits.get(pair, 0) + 1


def _journal_stats() -> Dict[str, Any]:
    closed = wins = 0
    total_r = 0.0
    p = Path("trade_journal.json")
    if p.exists():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            trades = raw if isinstance(raw, list) else raw.get("trades", [])
            for t in trades:
                st = str(t.get("status", t.get("result", ""))).upper()
                if st in {"WIN", "LOSS", "TP1", "TP2", "TP3", "SL", "CLOSED"}:
                    closed += 1
                    if st.startswith("WIN") or st.startswith("TP"):
                        wins += 1
                    r_raw = t.get("rr", t.get("r_multiple", t.get("pnl_r", 0.0)))
                    total_r += float(str(r_raw).replace("R", "").replace("+", "") or 0)
        except Exception:
            pass
    win_rate = (wins / closed * 100.0) if closed else 0.0
    return {"closed": closed, "win_rate": win_rate, "total_r": total_r}


def _min_score() -> Any:
    p = Path("learned_params.json")
    if p.exists():
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict) and "min_score" in d:
                return d["min_score"]
        except Exception:
            pass
    return 65


def maybe_send_daily_summary(stats: Dict[str, Any], now_utc: datetime, token: str, chat_id: str) -> None:
    if stats.get("sent") or not token or not chat_id:
        return
    if not (now_utc.hour > 21 or (now_utc.hour == 21 and now_utc.minute >= 0)):
        return

    j = _journal_stats()
    waits_txt = ", ".join(f"{k}: {v} WAIT" for k, v in sorted(stats.get("waits", {}).items())) or "0 WAIT"
    sign = "+" if j["total_r"] > 0 else ""
    text = (
        f"📊 Rezumat zilnic ({stats['date']} UTC)\n"
        f"• Rulări: {stats['runs']} | Semnale: {stats['signals']} | {waits_txt}\n"
        f"• Închise: {j['closed']} | WinRate: {j['win_rate']:.1f}%\n"
        f"• Total R: {sign}{j['total_r']:.1f}R | min_score: {_min_score()}"
    )
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=15,
        )
        if r.ok:
            stats["sent"] = True
    except Exception:
        pass
