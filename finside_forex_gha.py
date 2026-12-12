import os
import json
import time
import urllib.request
import urllib.parse
from datetime import datetime, timezone, timedelta

# ==============================================================================
# FINSIDE ZING FOREX & GOLD 24/5 SCANNER (v3.2 - SESSION-SPLIT SHIELD EDITION)
# ==============================================================================

TWELVE_DATA_API_KEY = os.environ.get("TWELVE_DATA_API_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("FOREX_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

PAIRS = ["XAU/USD", "EUR/USD", "GBP/USD", "USD/JPY"]
STATE_FILE = "forex_zing_state.json"
INITIAL_CAPITAL = 10000.0
RISK_PER_TRADE_PCT = 0.01   # 1% risk per virtual trade
MAX_SESSION_SL_LIMIT = 2    # 2 SL limit for Asian session, resets to 2 SL at 12:00 PM IST for London/NY

MIN_SL_FLOOR = {
    "XAU/USD": 3.00,     # Minimum $3.00 SL for Gold
    "USD/JPY": 0.120,    # Minimum 12 pips for USD/JPY
    "EUR/USD": 0.00100,  # Minimum 10 pips for EUR/USD
    "GBP/USD": 0.00100   # Minimum 10 pips for GBP/USD
}


def get_ist_now():
    return datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)


def is_forex_market_open():
    """Forex & Gold market runs 24/5: Mon 02:30 IST to Sat 02:30 IST."""
    now_ist = get_ist_now()
    wd = now_ist.weekday()  # Mon=0 ... Sun=6
    hr = now_ist.hour
    minute = now_ist.minute
    if wd == 6:
        return False
    if wd == 5 and (hr > 2 or (hr == 2 and minute >= 30)):
        return False
    if wd == 0 and (hr < 2 or (hr == 2 and minute < 30)):
        return False
    return True


def is_early_asian_dead_zone():
    """Pause all new entries during 05:00 - 08:00 IST Tokyo open whipsaw window."""
    hr = get_ist_now().hour
    return 5 <= hr < 8


def get_shield_bucket():
    """Splits daily loss shield into two independent windows: ASIAN vs LONDON_NY."""
    now_ist = get_ist_now()
    hr = now_ist.hour
    # Window 1: 05:00 to 11:59 IST (Asian Session)
    if 5 <= hr < 12:
        return f"{now_ist.strftime('%Y-%m-%d')}_ASIAN", "Asian Session"
    # Window 2: 12:00 IST to 04:59 IST next morning (London & NY Sessions)
    if hr >= 12:
        session_date = now_ist.strftime("%Y-%m-%d")
    else:
        session_date = (now_ist - timedelta(days=1)).strftime("%Y-%m-%d")
    return f"{session_date}_LONDON_NY", "London & NY Session"


def get_session_tag():
    hr = get_ist_now().hour
    if 5 <= hr < 8:
        return "Early Asian Dead-Zone ⏸️"
    elif 8 <= hr < 12:
        return "Asian / Sydney Session 🌏"
    elif 12 <= hr < 17:
        return "London Session 🇬🇧"
    elif 17 <= hr < 22:
        return "London-NY Overlap 🔥"
    else:
        return "New York Session 🇺🇸"


def is_pair_allowed_in_current_session(symbol):
    """Restrict EUR/USD & GBP/USD to active London/NY hours (12:00 - 23:00 IST)."""
    if symbol in ["EUR/USD", "GBP/USD"]:
        hr = get_ist_now().hour
        return 12 <= hr < 23
    return True


def get_trade_symbol(trade):
    """Safely extracts symbol/pair from both old and new trade dictionaries."""
    return trade.get("symbol") or trade.get("pair") or "Unknown"


def send_telegram(text, chat_id=None):
    target_id = chat_id or TELEGRAM_CHAT_ID
    if not TELEGRAM_BOT_TOKEN or not target_id:
        print("Telegram credentials missing.")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": target_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }
    data = urllib.parse.urlencode(payload).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=data)
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
    except Exception as e:
        print(f"Telegram Send Error: {e}")


def get_telegram_updates(offset=0):
    if not TELEGRAM_BOT_TOKEN:
        return {}
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates?offset={offset}&timeout=5"
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        print(f"Telegram Updates Error: {e}")
        return {}


def load_state():
    bucket_key, _ = get_shield_bucket()
    default_state = {
        "capital": INITIAL_CAPITAL,
        "initial_capital": INITIAL_CAPITAL,
        "open_trades": [],
        "closed_trades": [],
        "last_signal_candle": {},
        "htf_cache": {},
        "shield_bucket_key": bucket_key,
        "session_sl_count": 0,
        "shield_notified_bucket": "",
        "last_update_id": 0
    }
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                data = json.load(f)

            if "capital" not in data:
                for legacy_key in ["balance", "current_balance", "wallet"]:
                    if legacy_key in data:
                        data["capital"] = float(data[legacy_key])
                        break

            for k, v in default_state.items():
                if k not in data:
                    data[k] = v

            for t in data.get("open_trades", []):
                if "symbol" not in t:
                    t["symbol"] = t.get("pair", "Unknown")
                if "tp1" not in t:
                    entry = float(t.get("entry", 0))
                    sl = float(t.get("sl", t.get("stop_loss", entry)))
                    risk_dist = abs(entry - sl)
                    t["sl"] = sl
                    t["tp2"] = float(t.get("tp2", t.get("target", entry)))
                    t["tp1"] = round(entry + risk_dist if t.get("direction") == "BUY" else entry - risk_dist, 5)
                if "risk_amt" not in t:
                    t["risk_amt"] = round(data["capital"] * RISK_PER_TRADE_PCT, 2)

            for t in data.get("closed_trades", []):
                if "symbol" not in t:
                    t["symbol"] = t.get("pair", "Unknown")

            if data["closed_trades"] and data["capital"] == INITIAL_CAPITAL:
                total_hist_pnl = sum(float(t.get("pnl", 0.0)) for t in data["closed_trades"])
                if abs(total_hist_pnl) > 0:
                    data["capital"] = round(INITIAL_CAPITAL + total_hist_pnl, 2)

            # Reset SL counter automatically when switching between ASIAN and LONDON_NY buckets
            if data.get("shield_bucket_key") != bucket_key:
                data["shield_bucket_key"] = bucket_key
                data["session_sl_count"] = 0

            return data
        except Exception as e:
            print(f"State Load Error: {e}")
    return default_state


def save_state(state):
    try:
        with open(STATE_FILE, "w") as f:
            json.dump(state, f, indent=2)
    except Exception as e:
        print(f"State Save Error: {e}")


def fetch_candles(symbol, interval="15min", outputsize=60):
    encoded_sym = urllib.parse.quote(symbol)
    url = (
        f"https://api.twelvedata.com/time_series?symbol={encoded_sym}"
        f"&interval={interval}&outputsize={outputsize}&apikey={TWELVE_DATA_API_KEY}"
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "FinsideForexBot/3.2"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        if raw.get("status") != "ok" or "values" not in raw:
            print(f"TwelveData Error ({symbol} {interval}): {raw.get('message', raw)}")
            return []
        candles = []
        for row in reversed(raw["values"]):
            candles.append({
                "datetime": row["datetime"],
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"])
            })
        return candles
    except Exception as e:
        print(f"Fetch Error ({symbol} {interval}): {e}")
        return []


def get_cached_1h_trend(symbol, state):
    """Caches 1H EMA Trend for 55 minutes to conserve API credits."""
    now_ts = time.time()
    cache_entry = state.get("htf_cache", {}).get(symbol)
    if cache_entry and (now_ts - cache_entry.get("updated_at", 0)) < 3300:
        return cache_entry["trend"]

    c1h = fetch_candles(symbol, "1h", 35)
    time.sleep(8)
    if not c1h or len(c1h) < 25:
        return cache_entry["trend"] if cache_entry else None

    closes_1h = [c["close"] for c in c1h[:-1]]
    ema9_1h = calc_ema(closes_1h, 9)[-1]
    ema21_1h = calc_ema(closes_1h, 21)[-1]
    trend = "BULL" if ema9_1h > ema21_1h else "BEAR"

    state.setdefault("htf_cache", {})[symbol] = {
        "trend": trend,
        "updated_at": now_ts
    }
    return trend


# ==============================================================================
# TECHNICAL INDICATORS
# ==============================================================================

def calc_ema(values, period):
    if len(values) < period:
        return [values[-1]] * len(values)
    k = 2 / (period + 1)
    ema = [sum(values[:period]) / period]
    for price in values[period:]:
        ema.append(price * k + ema[-1] * (1 - k))
    return [ema[0]] * (period - 1) + ema


def calc_atr(candles, period=14):
    if len(candles) < period + 1:
        return 0.0
    trs = []
    for i in range(1, len(candles)):
        h = candles[i]["high"]
        l = candles[i]["low"]
        pc = candles[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr


def calc_adx(candles, period=14):
    if len(candles) < period * 2:
        return 0.0
    plus_dm, minus_dm, tr_list = [], [], []
    for i in range(1, len(candles)):
        up = candles[i]["high"] - candles[i - 1]["high"]
        down = candles[i - 1]["low"] - candles[i]["low"]
        plus_dm.append(up if (up > down and up > 0) else 0.0)
        minus_dm.append(down if (down > up and down > 0) else 0.0)
        h, l, pc = candles[i]["high"], candles[i]["low"], candles[i - 1]["close"]
        tr_list.append(max(h - l, abs(h - pc), abs(l - pc)))

    atr = sum(tr_list[:period])
    p_di_s = sum(plus_dm[:period])
    m_di_s = sum(minus_dm[:period])
    dx_list = []

    for i in range(period, len(tr_list)):
        atr = atr - (atr / period) + tr_list[i]
        p_di_s = p_di_s - (p_di_s / period) + plus_dm[i]
        m_di_s = m_di_s - (m_di_s / period) + minus_dm[i]
        p_di = 100 * (p_di_s / atr) if atr else 0
        m_di = 100 * (m_di_s / atr) if atr else 0
        denom = p_di + m_di
        dx_list.append(100 * abs(p_di - m_di) / denom if denom else 0)

    if len(dx_list) < period:
        return sum(dx_list) / len(dx_list) if dx_list else 0.0
    adx = sum(dx_list[:period]) / period
    for dx in dx_list[period:]:
        adx = (adx * (period - 1) + dx) / period
    return adx


def calc_supertrend(candles, period=10, multiplier=3.0):
    if len(candles) < period + 2:
        return "NEUTRAL", 0.0
    atr = calc_atr(candles[:-1], period)
    hl2 = (candles[-2]["high"] + candles[-2]["low"]) / 2
    upper = hl2 + multiplier * atr
    lower = hl2 - multiplier * atr
    close_prev = candles[-2]["close"]
    if close_prev > upper:
        return "BUY", lower
    elif close_prev < lower:
        return "SELL", upper
    return ("BUY" if close_prev >= hl2 else "SELL"), (lower if close_prev >= hl2 else upper)


def calc_bollinger(closes, period=20, std_mult=2.0):
    if len(closes) < period:
        return closes[-1], closes[-1], closes[-1]
    window = closes[-period:]
    sma = sum(window) / period
    variance = sum((x - sma) ** 2 for x in window) / period
    sd = variance ** 0.5
    return sma + std_mult * sd, sma, sma - std_mult * sd


# ==============================================================================
# FINSIDE ZING MULTI-STRATEGY ENGINE
# ==============================================================================

def analyze_pair(symbol, candles_15m, htf_trend):
    if len(candles_15m) < 40 or not htf_trend:
        return None

    c_sig = candles_15m[-2]
    c_prev = candles_15m[-3]
    closes_15 = [c["close"] for c in candles_15m[:-1]]

    adx_val = calc_adx(candles_15m[:-1], 14)
    if adx_val < 20.0:
        return None

    atr_val = calc_atr(candles_15m[:-1], 14)
    if atr_val <= 0:
        return None

    ema9 = calc_ema(closes_15, 9)
    ema21 = calc_ema(closes_15, 21)
    st_dir, _ = calc_supertrend(candles_15m, 10, 3.0)
    bb_up, _, bb_low = calc_bollinger(closes_15, 20, 2.0)

    signal_dir = None
    strategy_name = None

    # 1. EMA 9/21 Crossover + 1H Alignment
    if ema9[-2] <= ema21[-2] and ema9[-1] > ema21[-1] and htf_trend == "BULL":
        signal_dir, strategy_name = "BUY", "1H Trend + 15M EMA Cross"
    elif ema9[-2] >= ema21[-2] and ema9[-1] < ema21[-1] and htf_trend == "BEAR":
        signal_dir, strategy_name = "SELL", "1H Trend + 15M EMA Cross"

    # 2. Supertrend + Prime EMA Scalper
    elif st_dir == "BUY" and c_sig["close"] > ema9[-1] and c_prev["close"] <= ema9[-2] and htf_trend == "BULL":
        signal_dir, strategy_name = "BUY", "Supertrend + Prime Scalper"
    elif st_dir == "SELL" and c_sig["close"] < ema9[-1] and c_prev["close"] >= ema9[-2] and htf_trend == "BEAR":
        signal_dir, strategy_name = "SELL", "Supertrend + Prime Scalper"

    # 3. Inside Candle Breakout
    elif c_sig["high"] < c_prev["high"] and c_sig["low"] > c_prev["low"]:
        live_c = candles_15m[-1]
        if live_c["close"] > c_prev["high"] and htf_trend == "BULL":
            signal_dir, strategy_name = "BUY", "Inside Candle Breakout"
        elif live_c["close"] < c_prev["low"] and htf_trend == "BEAR":
            signal_dir, strategy_name = "SELL", "Inside Candle Breakout"

    # 4. Bollinger Band Trend Pullback
    elif c_prev["low"] <= bb_low and c_sig["close"] > bb_low and c_sig["close"] > c_sig["open"] and htf_trend == "BULL":
        signal_dir, strategy_name = "BUY", "Bollinger Trend Pullback"
    elif c_prev["high"] >= bb_up and c_sig["close"] < bb_up and c_sig["close"] < c_sig["open"] and htf_trend == "BEAR":
        signal_dir, strategy_name = "SELL", "Bollinger Trend Pullback"

    if not signal_dir:
        return None

    decimals = 2 if "XAU" in symbol else (3 if "JPY" in symbol else 5)
    entry = round(candles_15m[-1]["close"], decimals)

    raw_sl_dist = 1.5 * atr_val
    min_floor = MIN_SL_FLOOR.get(symbol, 0.0)
    sl_dist = round(max(raw_sl_dist, min_floor), decimals)

    if signal_dir == "BUY":
        sl = round(entry - sl_dist, decimals)
        tp1 = round(entry + sl_dist, decimals)
        tp2 = round(entry + (1.75 * sl_dist), decimals)
    else:
        sl = round(entry + sl_dist, decimals)
        tp1 = round(entry - sl_dist, decimals)
        tp2 = round(entry - (1.75 * sl_dist), decimals)

    return {
        "symbol": symbol,
        "direction": signal_dir,
        "strategy": strategy_name,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "adx": round(adx_val, 1),
        "candle_time": c_sig["datetime"],
        "decimals": decimals
    }


# ==============================================================================
# VIRTUAL PAPER TRADING ENGINE (WITH SAME-RUN BUG FIX)
# ==============================================================================

def update_open_trades(state, latest_bars):
    remaining_trades = []
    for trade in state["open_trades"]:
        # Skip SL/TP evaluation on the exact run the trade was just opened (prevents old candle high/low false hit)
        if trade.pop("just_opened", False):
            remaining_trades.append(trade)
            continue

        sym = get_trade_symbol(trade)
        if sym not in latest_bars:
            remaining_trades.append(trade)
            continue

        bar = latest_bars[sym]
        c_high = bar["high"]
        c_low = bar["low"]

        direction = trade.get("direction", "BUY")
        entry = float(trade["entry"])
        tp1 = float(trade["tp1"])
        tp2 = float(trade["tp2"])
        risk_amt = float(trade.get("risk_amt", 100.0))

        if direction == "BUY":
            if not trade.get("trailed_to_cost") and c_high >= tp1:
                trade["sl"] = entry
                trade["trailed_to_cost"] = True
                send_telegram(
                    f"🛡️ <b>COST TRAIL ACTIVATED: {sym} (BUY)</b>\n"
                    f"• Price reached 1:1 (<code>{tp1}</code>)\n"
                    f"• Stop-Loss moved to Entry (<code>{entry}</code>)"
                )

            if c_high >= tp2:
                pnl = round(risk_amt * 1.75, 2)
                state["capital"] = round(state["capital"] + pnl, 2)
                trade.update({
                    "exit_price": tp2,
                    "pnl": pnl,
                    "result": "TARGET_HIT",
                    "closed_at": get_ist_now().strftime("%Y-%m-%d %H:%M IST")
                })
                state["closed_trades"].append(trade)
                send_telegram(
                    f"✅ <b>TRADE CLOSED: {sym} (BUY)</b>\n"
                    f"Reason: Target Hit 🎯\n"
                    f"Entry: <code>{entry}</code> | Exit: <code>{tp2}</code>\n"
                    f"Realized P&L: <b>+${pnl}</b>\n"
                    f"New Balance: <b>${state['capital']}</b>"
                )
                continue

            if c_low <= float(trade["sl"]):
                is_be = trade.get("trailed_to_cost", False)
                pnl = 0.0 if is_be else -risk_amt
                state["capital"] = round(state["capital"] + pnl, 2)
                reason_txt = "Breakeven Exit (Cost-Trailed) 🛡️" if is_be else "Stop-Loss Hit ❌"
                if not is_be:
                    state["session_sl_count"] = state.get("session_sl_count", 0) + 1
                trade.update({
                    "exit_price": trade["sl"],
                    "pnl": pnl,
                    "result": "BREAKEVEN_EXIT" if is_be else "SL_HIT",
                    "closed_at": get_ist_now().strftime("%Y-%m-%d %H:%M IST")
                })
                state["closed_trades"].append(trade)
                icon = "🛡️" if is_be else "❌"
                send_telegram(
                    f"{icon} <b>TRADE CLOSED: {sym} (BUY)</b>\n"
                    f"Reason: {reason_txt}\n"
                    f"Entry: <code>{entry}</code> | Exit: <code>{trade['sl']}</code>\n"
                    f"Realized P&L: <b>${pnl}</b>\n"
                    f"New Balance: <b>${state['capital']}</b>"
                )
                continue

        else:  # SELL
            if not trade.get("trailed_to_cost") and c_low <= tp1:
                trade["sl"] = entry
                trade["trailed_to_cost"] = True
                send_telegram(
                    f"🛡️ <b>COST TRAIL ACTIVATED: {sym} (SELL)</b>\n"
                    f"• Price reached 1:1 (<code>{tp1}</code>)\n"
                    f"• Stop-Loss moved to Entry (<code>{entry}</code>)"
                )

            if c_low <= tp2:
                pnl = round(risk_amt * 1.75, 2)
                state["capital"] = round(state["capital"] + pnl, 2)
                trade.update({
                    "exit_price": tp2,
                    "pnl": pnl,
                    "result": "TARGET_HIT",
                    "closed_at": get_ist_now().strftime("%Y-%m-%d %H:%M IST")
                })
                state["closed_trades"].append(trade)
                send_telegram(
                    f"✅ <b>TRADE CLOSED: {sym} (SELL)</b>\n"
                    f"Reason: Target Hit 🎯\n"
                    f"Entry: <code>{entry}</code> | Exit: <code>{tp2}</code>\n"
                    f"Realized P&L: <b>+${pnl}</b>\n"
                    f"New Balance: <b>${state['capital']}</b>"
                )
                continue

            if c_high >= float(trade["sl"]):
                is_be = trade.get("trailed_to_cost", False)
                pnl = 0.0 if is_be else -risk_amt
                state["capital"] = round(state["capital"] + pnl, 2)
                reason_txt = "Breakeven Exit (Cost-Trailed) 🛡️" if is_be else "Stop-Loss Hit ❌"
                if not is_be:
                    state["session_sl_count"] = state.get("session_sl_count", 0) + 1
                trade.update({
                    "exit_price": trade["sl"],
                    "pnl": pnl,
                    "result": "BREAKEVEN_EXIT" if is_be else "SL_HIT",
                    "closed_at": get_ist_now().strftime("%Y-%m-%d %H:%M IST")
                })
                state["closed_trades"].append(trade)
                icon = "🛡️" if is_be else "❌"
                send_telegram(
                    f"{icon} <b>TRADE CLOSED: {sym} (SELL)</b>\n"
                    f"Reason: {reason_txt}\n"
                    f"Entry: <code>{entry}</code> | Exit: <code>{trade['sl']}</code>\n"
                    f"Realized P&L: <b>${pnl}</b>\n"
                    f"New Balance: <b>${state['capital']}</b>"
                )
                continue

        remaining_trades.append(trade)
    state["open_trades"] = remaining_trades


def process_commands(state, market_snapshot=None):
    updates = get_telegram_updates(state.get("last_update_id", 0) + 1)
    if not updates.get("ok"):
        return
    for upd in updates.get("result", []):
        state["last_update_id"] = upd["update_id"]
        msg = upd.get("message", {})
        text = msg.get("text", "").strip().lower()
        chat_id = str(msg.get("chat", {}).get("id", ""))
        if not text:
            continue

        if text in ["/start", "/help"]:
            send_telegram(
                "🤖 <b>FINSIDE ZING FOREX & GOLD BOT (v3.2 SESSION SHIELD)</b>\n\n"
                "• /market - Live Prices, 1H Trend & ADX Status\n"
                "• /status - Wallet Balance, Session Shield & Win Rate\n"
                "• /virtual - Virtual Account & Active Trades Summary\n"
                "• /open - Active Paper Trades\n"
                "• /pnl - Pair-wise Performance\n"
                "• /reset - Reset $10,000 Paper Wallet",
                chat_id
            )
        elif text == "/market":
            if not market_snapshot:
                send_telegram("⏳ மார்க்கெட் டேட்டா சேகரிக்கப்படுகிறது. அடுத்த சுழற்சியில் மீண்டும் முயற்சிக்கவும்.", chat_id)
            else:
                lines = [f"📡 <b>LIVE FOREX & GOLD MARKET PULSE</b>\n<i>Session: {get_session_tag()}</i>\n"]
                for sym, info in market_snapshot.items():
                    trend_icon = "🟢 BULL" if info["trend"] == "BULL" else "🔴 BEAR"
                    adx_status = "⚡ Strong" if info["adx"] >= 20 else "💤 Sideways"
                    if is_early_asian_dead_zone():
                        sess_note = " [⏸️ 5-8 AM Dead-Zone]"
                    elif not is_pair_allowed_in_current_session(sym):
                        sess_note = " [⏸️ Asian Pause]"
                    else:
                        sess_note = ""
                    lines.append(
                        f"• <b>{sym}</b>: <code>{info['price']}</code>{sess_note}\n"
                        f"  1H Trend: {trend_icon} | ADX: {info['adx']} ({adx_status})"
                    )
                send_telegram("\n".join(lines), chat_id)
        elif text in ["/status", "/virtual"]:
            total_closed = len(state["closed_trades"])
            wins = sum(1 for t in state["closed_trades"] if float(t.get("pnl", 0)) > 0)
            losses = sum(1 for t in state["closed_trades"] if float(t.get("pnl", 0)) < 0)
            be = sum(1 for t in state["closed_trades"] if float(t.get("pnl", 0)) == 0)
            net_pnl = round(state["capital"] - state["initial_capital"], 2)
            win_rate = round((wins / total_closed * 100), 1) if total_closed > 0 else 0.0
            _, bucket_label = get_shield_bucket()
            sl_sess = state.get("session_sl_count", 0)
            if is_early_asian_dead_zone():
                shield_status = "⏸️ Early Asian Dead-Zone (Resumes 8:00 AM IST)"
            elif sl_sess >= MAX_SESSION_SL_LIMIT:
                shield_status = f"🛑 PAUSED ({sl_sess}/{MAX_SESSION_SL_LIMIT} SL in {bucket_label})"
            else:
                shield_status = f"🟢 OK ({sl_sess}/{MAX_SESSION_SL_LIMIT} SL in {bucket_label})"
            msg_lines = [
                f"📊 <b>FINSIDE FOREX WALLET STATUS</b>",
                f"• Session: {get_session_tag()}",
                f"• Session Shield: {shield_status}",
                f"• Balance: <b>${state['capital']}</b> (Net: ${net_pnl})",
                f"• Open: {len(state['open_trades'])} | Closed: {total_closed} (✅{wins} ❌{losses} 🛡️{be})",
                f"• Win Rate: <b>{win_rate}%</b>"
            ]
            if state["open_trades"]:
                msg_lines.append("\n📌 <b>OPEN POSITIONS:</b>")
                for t in state["open_trades"]:
                    sym = get_trade_symbol(t)
                    trail = " [🛡️ Trailed]" if t.get("trailed_to_cost") else ""
                    msg_lines.append(f"• {sym} ({t.get('direction')}) @ <code>{t.get('entry')}</code> | SL: <code>{t.get('sl')}</code> | TP2: <code>{t.get('tp2')}</code>{trail}")
            send_telegram("\n".join(msg_lines), chat_id)
        elif text == "/open":
            if not state["open_trades"]:
                send_telegram("📭 தற்போது Open Trades எதுவும் இல்லை.", chat_id)
            else:
                lines = ["📌 <b>ACTIVE FOREX PAPER TRADES:</b>\n"]
                for t in state["open_trades"]:
                    sym = get_trade_symbol(t)
                    trail = " [🛡️ Cost Trailed]" if t.get("trailed_to_cost") else ""
                    lines.append(
                        f"• <b>{sym}</b> ({t.get('direction')}){trail}\n"
                        f"  Entry: <code>{t.get('entry')}</code> | SL: <code>{t.get('sl')}</code> | TP1: <code>{t.get('tp1')}</code> | TP2: <code>{t.get('tp2')}</code>"
                    )
                send_telegram("\n".join(lines), chat_id)
        elif text == "/pnl":
            pair_stats = {}
            for t in state["closed_trades"]:
                p = get_trade_symbol(t)
                pair_stats[p] = pair_stats.get(p, 0.0) + float(t.get("pnl", 0.0))
            if not pair_stats:
                send_telegram("📉 இன்னும் Closed Trades எதுவும் பதிவாகவில்லை.", chat_id)
            else:
                lines = ["📈 <b>PAIR-WISE PNL REPORT:</b>\n"]
                for sym, pnl_val in pair_stats.items():
                    lines.append(f"• {sym}: <b>${round(pnl_val, 2)}</b>")
                send_telegram("\n".join(lines), chat_id)
        elif text == "/reset":
            bucket_key, _ = get_shield_bucket()
            state.update({
                "capital": INITIAL_CAPITAL,
                "open_trades": [],
                "closed_trades": [],
                "last_signal_candle": {},
                "shield_bucket_key": bucket_key,
                "session_sl_count": 0,
                "shield_notified_bucket": ""
            })
            send_telegram("🔄 Virtual Wallet $10,000-க்கு ரீசெட் செய்யப்பட்டது!", chat_id)


def run_once():
    now_ist = get_ist_now()
    bucket_key, bucket_label = get_shield_bucket()
    print(f"[{now_ist.strftime('%Y-%m-%d %H:%M IST')}] Running Pro Forex Scan (v3.2)...")
    state = load_state()

    if not is_forex_market_open():
        process_commands(state, None)
        print("Weekend Market Closed. Skipping scan.")
        save_state(state)
        return

    latest_bars = {}
    market_snapshot = {}
    current_session = get_session_tag()
    dead_zone_active = is_early_asian_dead_zone()
    shield_triggered = state.get("session_sl_count", 0) >= MAX_SESSION_SL_LIMIT

    if shield_triggered and state.get("shield_notified_bucket") != bucket_key:
        state["shield_notified_bucket"] = bucket_key
        next_window_msg = (
            "மதியம் 12:00 PM IST (London Open)-க்கு புதிய 2-SL வரம்புடன் தானாக ரீசெட் ஆகும்."
            if "ASIAN" in bucket_key
            else "நாளை காலை 8:00 AM IST-க்கு புதிய வரம்புடன் தானாக ரீசெட் ஆகும்."
        )
        send_telegram(
            f"🛡️ <b>SESSION LOSS SHIELD TRIGGERED ({MAX_SESSION_SL_LIMIT} SL in {bucket_label})</b>\n"
            f"{bucket_label}-ல் {MAX_SESSION_SL_LIMIT} ஸ்டாப்-லாஸ் விழுந்ததால் புதிய சிக்னல்கள் தற்காலிகமாக நிறுத்தப்பட்டுள்ளன.\n"
            f"• {next_window_msg} (Open trades தொடர்ந்து கண்காணிக்கப்படும்)."
        )

    for sym in PAIRS:
        c15 = fetch_candles(sym, "15min", 60)
        time.sleep(8)
        htf_trend = get_cached_1h_trend(sym, state)

        if not c15 or not htf_trend:
            continue

        latest_bars[sym] = {
            "high": max(c15[-1]["high"], c15[-2]["high"]),
            "low": min(c15[-1]["low"], c15[-2]["low"]),
            "close": c15[-1]["close"]
        }

        adx_val = round(calc_adx(c15[:-1], 14), 1)
        decimals = 2 if "XAU" in sym else (3 if "JPY" in sym else 5)
        market_snapshot[sym] = {
            "price": round(c15[-1]["close"], decimals),
            "trend": htf_trend,
            "adx": adx_val
        }

        if dead_zone_active or shield_triggered:
            continue
        if any(get_trade_symbol(t) == sym for t in state["open_trades"]):
            continue
        if not is_pair_allowed_in_current_session(sym):
            continue

        sig = analyze_pair(sym, c15, htf_trend)
        if sig and state["last_signal_candle"].get(sym) != sig["candle_time"]:
            state["last_signal_candle"][sym] = sig["candle_time"]
            risk_amt = round(state["capital"] * RISK_PER_TRADE_PCT, 2)
            state["open_trades"].append({
                "symbol": sym,
                "direction": sig["direction"],
                "strategy": sig["strategy"],
                "session": current_session,
                "entry": sig["entry"],
                "sl": sig["sl"],
                "tp1": sig["tp1"],
                "tp2": sig["tp2"],
                "risk_amt": risk_amt,
                "decimals": sig["decimals"],
                "trailed_to_cost": False,
                "just_opened": True,
                "opened_at": now_ist.strftime("%Y-%m-%d %H:%M IST")
            })
            send_telegram(
                f"🚨 <b>NEW FOREX SIGNAL: {sym}</b>\n"
                f"Action: <b>{sig['direction']}</b> | Strategy: {sig['strategy']} (ADX: {sig['adx']})\n"
                f"Session: {current_session}\n"
                f"Entry: <code>{sig['entry']}</code>\n"
                f"Stop-Loss: <code>{sig['sl']}</code>\n"
                f"Cost-Trail (1:1): <code>{sig['tp1']}</code>\n"
                f"Target: <code>{sig['tp2']}</code>\n"
                f"Risk: <b>${risk_amt} (1%)</b>"
            )

    process_commands(state, market_snapshot)
    update_open_trades(state, latest_bars)
    save_state(state)
    print("Pro Forex Scan (v3.2) Completed Successfully.")


if __name__ == "__main__":
    run_once()
