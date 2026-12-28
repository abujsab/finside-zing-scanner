import os
import re
import json
import time
import pyotp
import pytz
import requests
import numpy as np
import pandas as pd
from datetime import datetime, timedelta
from SmartApi import SmartConnect

# ================= 1. API & TELEGRAM CREDENTIALS (GitHub Secrets) =================
API_KEY = os.environ.get("ANGEL_API_KEY", "").strip()
CLIENT_ID = os.environ.get("ANGEL_CLIENT_ID", "").strip()
PASSWORD = os.environ.get("ANGEL_PASSWORD", "").strip()
TOTP_SECRET = os.environ.get("ANGEL_TOTP_SECRET", "").strip()

TELEGRAM_BOT_TOKEN = os.environ.get("FNO_TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
BROKER_CHANNEL_ID = os.environ.get("BROKER_CHANNEL_ID", "").strip()

# ================= 2. INSTITUTIONAL v3.4 PARAMETERS =================
IST = pytz.timezone('Asia/Kolkata')

WATCHLIST = [
    {"name": "NIFTY 50", "exchange": "NSE", "token": "99926000", "opt_prefix": "NIFTY", "lot_size": 65, "strike_step": 50},
    {"name": "BANK NIFTY", "exchange": "NSE", "token": "99926009", "opt_prefix": "BANKNIFTY", "lot_size": 30, "strike_step": 100}
]

FNO_START_CAPITAL = 100000.0
EQUITY_START_CAPITAL = 100000.0
EQUITY_RISK_PER_TRADE = 1500.0
FNO_MAX_SL_RUPEES = 900.0        # ~30 pts BN / ~14 pts NIFTY breathing room

# Smart 2 + 1 & Profit-Lock Shield Parameters
MORNING_MAX_FNO_SL = 2           # 9:30 AM - 12:30 PM max 2 SL
AFTERNOON_MAX_TOTAL_SL = 3       # 12:30 PM - 3:00 PM unlocks +1 SL (Total 3 SL) if morning profit < 1500
PROFIT_LOCK_THRESHOLD = 1500.0   # If morning profit >= ₹1,500, allow max 1 SL in afternoon
AFTERNOON_PROFIT_LOCK_SL = 1
MAX_ON_DEMAND_BROKER_FNO = 2     # Separate daily quota for /angel F&O calls
MAX_DAILY_EQUITY_SL = 3
ZING_COOLDOWN_MINS = 15          # 15-min cooldown per index after SL
ADX_MIN_THRESHOLD = 20.0         # v3.4: Lowered from 24 to 20, NO upper exhaustion cap

# =====================================================================

def get_ist_now():
    return datetime.now(IST)

def get_today_str():
    return get_ist_now().strftime("%Y-%m-%d")

def get_state_filename():
    return f"zing_state_{get_today_str()}.json"

def load_daily_state():
    fname = get_state_filename()
    if os.path.exists(fname):
        try:
            with open(fname, "r", encoding="utf-8") as f:
                data = json.load(f)
                data["sent_alerts"] = set(data.get("sent_alerts", []))
                data.setdefault("orb_levels", {})
                data.setdefault("orb_taken", {})
                return data
        except Exception as e:
            print("State Load Error:", e)
    return {
        "date": get_today_str(),
        "last_update_id": 0,
        "sent_alerts": set(),
        "index_cooldowns": {},
        "orb_levels": {},
        "orb_taken": {},
        "fno_wallet": {
            "capital": FNO_START_CAPITAL,
            "closed_pnl": 0.0,
            "morning_pnl": 0.0,
            "sl_count": 0,
            "afternoon_sl_count": 0,
            "broker_calls_taken": 0,
            "broker_sl_count": 0,
            "target_count": 0,
            "trail_count": 0,
            "cost_count": 0,
            "signals_count": 0,
            "open_trades": [],
            "trade_history": []
        },
        "equity_wallet": {
            "capital": EQUITY_START_CAPITAL,
            "closed_pnl": 0.0,
            "sl_count": 0,
            "target_count": 0,
            "calls_count": 0,
            "open_trades": [],
            "trade_history": []
        }
    }

def save_daily_state(state):
    fname = get_state_filename()
    try:
        serializable = dict(state)
        serializable["sent_alerts"] = list(state.get("sent_alerts", set()))
        with open(fname, "w", encoding="utf-8") as f:
            json.dump(serializable, f, indent=2)
    except Exception as e:
        print("State Save Error:", e)

def send_telegram(message, chat_id=None, parse_mode="HTML"):
    target_chat = chat_id if chat_id else TELEGRAM_CHAT_ID
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": target_chat, "text": message}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    try:
        requests.post(url, data=payload, timeout=10)
    except Exception as e:
        print("Telegram Send Error:", e)

def send_telegram_document(file_path, caption=""):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendDocument"
    try:
        with open(file_path, "rb") as f:
            requests.post(url, data={"chat_id": TELEGRAM_CHAT_ID, "caption": caption}, files={"document": f}, timeout=20)
    except Exception as e:
        print("Telegram Doc Error:", e)

def connect_angel():
    smart_api = SmartConnect(api_key=API_KEY)
    totp = pyotp.TOTP(TOTP_SECRET).now()
    data = smart_api.generateSession(CLIENT_ID, PASSWORD, totp)
    if not data or not data.get("status"):
        raise RuntimeError(f"Angel Login Failed: {data}")
    return smart_api

def is_afternoon_session(now_ist=None):
    if now_ist is None:
        now_ist = get_ist_now()
    return (now_ist.hour > 12) or (now_ist.hour == 12 and now_ist.minute >= 30)

def can_zing_take_new_fno_trade(state, now_ist=None):
    if now_ist is None:
        now_ist = get_ist_now()
    fno = state["fno_wallet"]
    sl_total = fno.get("sl_count", 0)
    aft_sl = fno.get("afternoon_sl_count", 0)
    morn_pnl = fno.get("morning_pnl", 0.0)

    if not is_afternoon_session(now_ist):
        if sl_total >= MORNING_MAX_FNO_SL:
            return False, f"Morning SL Shield ({sl_total}/{MORNING_MAX_FNO_SL}) — Afternoon slot opens at 12:30 PM"
        return True, "Morning Session Active"
    else:
        if morn_pnl >= PROFIT_LOCK_THRESHOLD and aft_sl >= AFTERNOON_PROFIT_LOCK_SL:
            return False, f"Profit-Lock Shield Active (Morning +₹{morn_pnl:,.0f} protected | {aft_sl}/{AFTERNOON_PROFIT_LOCK_SL} Afternoon SL used)"
        if sl_total >= AFTERNOON_MAX_TOTAL_SL:
            return False, f"Daily Max F&O Shield ({sl_total}/{AFTERNOON_MAX_TOTAL_SL} SL reached)"
        return True, "Afternoon Session Active"

# ================= 3. INSTRUMENT MASTER & LIVE PRICE =================
scrip_master_df = None

def load_scrip_master():
    global scrip_master_df
    if scrip_master_df is not None:
        return scrip_master_df
    url = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
    try:
        res = requests.get(url, timeout=25)
        df = pd.DataFrame(res.json())
        scrip_master_df = df[df["exch_seg"].isin(["NSE", "NFO"])].copy()
        return scrip_master_df
    except Exception as e:
        print("Scrip Master Load Error:", e)
        return None

def parse_expiry_hint(exp_hint):
    if not exp_hint:
        return None
    clean = re.sub(r"(\d+)(st|nd|rd|th)", r"\1", exp_hint.strip(), flags=re.IGNORECASE)
    for fmt in ("%d %b %Y", "%d %B %Y", "%d%b%Y", "%d %b", "%d %B"):
        try:
            dt = datetime.strptime(clean, fmt)
            if dt.year == 1900:
                dt = dt.replace(year=get_ist_now().year)
            return dt.replace(hour=0, minute=0, second=0, microsecond=0)
        except ValueError:
            continue
    return None

def find_option_contract(opt_prefix, strike, opt_type, expiry_hint=None):
    df = load_scrip_master()
    if df is None:
        return None, None
    today_dt = get_ist_now().replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    strike_str = str(int(strike * 100))
    sub = df[
        (df["exch_seg"] == "NFO") &
        (df["name"] == opt_prefix) &
        (df["instrumenttype"] == "OPTIDX") &
        (df["strike"].astype(str).str.split(".").str[0] == strike_str) &
        (df["symbol"].str.endswith(opt_type))
    ].copy()
    if sub.empty:
        return None, None
    sub["exp_dt"] = pd.to_datetime(sub["expiry"], format="%d%b%Y", errors="coerce")
    sub = sub[sub["exp_dt"] >= today_dt].sort_values("exp_dt")
    if sub.empty:
        return None, None

    target_dt = parse_expiry_hint(expiry_hint)
    if target_dt is not None:
        exact = sub[sub["exp_dt"] == target_dt]
        if not exact.empty:
            row = exact.iloc[0]
            return row["symbol"], str(row["token"])

    row = sub.iloc[0]
    return row["symbol"], str(row["token"])

def find_equity_token(symbol):
    df = load_scrip_master()
    if df is None:
        return None, None
    clean_sym = symbol.upper().replace("-EQ", "").strip()
    sub = df[(df["exch_seg"] == "NSE") & (df["symbol"] == f"{clean_sym}-EQ")]
    if sub.empty:
        sub = df[(df["exch_seg"] == "NSE") & (df["name"] == clean_sym)]
    if sub.empty:
        return None, None
    row = sub.iloc[0]
    return row["symbol"], str(row["token"])

def get_ltp(smart_api, exchange, trading_symbol, token):
    try:
        res = smart_api.ltpData(exchange, trading_symbol, token)
        if res and res.get("status") and res.get("data"):
            return float(res["data"]["ltp"])
        err_msg = str(res)
        if "Invalid Token" in err_msg or "AG8001" in err_msg or "AB1010" in err_msg:
            raise RuntimeError(f"Session Expired: {err_msg}")
    except RuntimeError:
        raise
    except Exception as e:
        print(f"LTP Error ({trading_symbol}):", e)
    return None

# ================= 4. CANDLE DATA & INDICATORS =================
def get_candles(smart_api, exchange, token, interval="TEN_MINUTE", days=5):
    now_ist = get_ist_now()
    to_date = now_ist.strftime("%Y-%m-%d %H:%M")
    from_date = (now_ist - timedelta(days=days)).strftime("%Y-%m-%d 09:15")
    params = {
        "exchange": exchange,
        "symboltoken": token,
        "interval": interval,
        "fromdate": from_date,
        "todate": to_date
    }
    try:
        res = smart_api.getCandleData(params)
        if res and res.get("status") and res.get("data"):
            df = pd.DataFrame(res["data"], columns=["timestamp", "open", "high", "low", "close", "volume"])
            for col in ["open", "high", "low", "close", "volume"]:
                df[col] = df[col].astype(float)
            return df
        err_msg = str(res)
        if "Invalid Token" in err_msg or "AG8001" in err_msg or "AB1010" in err_msg:
            raise RuntimeError(f"Candle API Failure ({token}): {err_msg}")
        print(f"Candle Rate-Limit/Warning ({token}): {err_msg}")
    except RuntimeError:
        raise
    except Exception as e:
        print(f"Candle Error ({token} {interval}):", e)
    return None

def add_indicators(df):
    df = df.copy()
    df['ema_5'] = df['close'].ewm(span=5, adjust=False).mean()
    df['ema_9'] = df['close'].ewm(span=9, adjust=False).mean()
    df['ema_21'] = df['close'].ewm(span=21, adjust=False).mean()

    delta = df['close'].diff()
    gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    df['rsi'] = (100 - (100 / (1 + rs))).fillna(50)

    sma20 = df['close'].rolling(20).mean()
    std20 = df['close'].rolling(20).std()
    df['bb_upper'] = sma20 + (2 * std20)
    df['bb_lower'] = sma20 - (2 * std20)

    hl = df['high'] - df['low']
    hc = (df['high'] - df['close'].shift()).abs()
    lc = (df['low'] - df['close'].shift()).abs()
    tr = pd.concat([hl, hc, lc], axis=1).max(axis=1)
    df['atr14'] = tr.ewm(alpha=1/14, adjust=False).mean()

    up_move = df['high'].diff()
    down_move = -df['low'].diff()
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
    atr_safe = df['atr14'].replace(0, np.nan)
    plus_di = 100 * (pd.Series(plus_dm, index=df.index).ewm(alpha=1/14, adjust=False).mean() / atr_safe)
    minus_di = 100 * (pd.Series(minus_dm, index=df.index).ewm(alpha=1/14, adjust=False).mean() / atr_safe)
    dx = (100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)).fillna(0)
    df['adx'] = dx.ewm(alpha=1/14, adjust=False).mean().fillna(0)

    hl2 = (df['high'] + df['low']) / 2
    atr10 = tr.ewm(alpha=1/10, adjust=False).mean()
    upperband = (hl2 + (3 * atr10)).copy()
    lowerband = (hl2 - (3 * atr10)).copy()
    st_dir = [1] * len(df)

    for i in range(1, len(df)):
        if df['close'].iloc[i] > upperband.iloc[i - 1]:
            st_dir[i] = 1
        elif df['close'].iloc[i] < lowerband.iloc[i - 1]:
            st_dir[i] = -1
        else:
            st_dir[i] = st_dir[i - 1]
            if st_dir[i] == 1 and lowerband.iloc[i] < lowerband.iloc[i - 1]:
                lowerband.iloc[i] = lowerband.iloc[i - 1]
            if st_dir[i] == -1 and upperband.iloc[i] > upperband.iloc[i - 1]:
                upperband.iloc[i] = upperband.iloc[i - 1]

    df['st_dir'] = st_dir
    return df

def get_15m_trend(smart_api, exchange, token):
    df15 = get_candles(smart_api, exchange, token, interval="FIFTEEN_MINUTE", days=5)
    if df15 is None or len(df15) < 25:
        return "NEUTRAL", 0.0
    df15 = add_indicators(df15)
    last = df15.iloc[-2]
    trend = "BULLISH" if last["st_dir"] == 1 else "BEARISH"
    return trend, round(float(last["adx"]), 1)

def get_or_update_orb_levels(df10, item, state):
    """Captures 9:15 AM - 9:45 AM Opening Range High/Low from today's first three 10m candles."""
    idx_name = item["name"]
    if idx_name in state.get("orb_levels", {}):
        return state["orb_levels"][idx_name]

    today_str = get_today_str()
    today_df = df10[df10["timestamp"].astype(str).str.startswith(today_str)].copy()
    if today_df.empty:
        return None

    # First three 10-min candles cover 09:15, 09:25, 09:35 -> range completes at 09:45 AM
    orb_df = today_df[today_df["timestamp"].astype(str).str[11:16].isin(["09:15", "09:25", "09:35"])]
    if len(orb_df) >= 3:
        orb_high = round(float(orb_df["high"].max()), 2)
        orb_low = round(float(orb_df["low"].min()), 2)
        state.setdefault("orb_levels", {})[idx_name] = {"high": orb_high, "low": orb_low}
        save_daily_state(state)
        return state["orb_levels"][idx_name]
    return None

# ================= 5. PURE ZING v3.4 STRATEGY ENGINE (ORB + HYBRID TREND) =================
def execute_zing_entry(smart_api, item, state, chosen_dir, matched, spot, adx10, trend_15m, candle_hhmm, entry_tag="10m Entry"):
    now_ist = get_ist_now()
    fno = state["fno_wallet"]

    atm_strike = round(spot / item["strike_step"]) * item["strike_step"]
    opt_symbol, opt_token = find_option_contract(item["opt_prefix"], atm_strike, chosen_dir)
    if not opt_symbol or not opt_token:
        return False

    time.sleep(0.3)
    entry_prem = get_ltp(smart_api, "NFO", opt_symbol, opt_token)
    if not entry_prem or entry_prem <= 10:
        return False

    lot_size = item["lot_size"]
    target_prem = round(entry_prem * 1.20, 1)
    max_sl_pts = FNO_MAX_SL_RUPEES / lot_size
    raw_sl_pts = entry_prem * 0.12
    sl_pts = min(max_sl_pts, raw_sl_pts)
    sl_prem = round(entry_prem - sl_pts, 1)

    step1_trig = round(entry_prem * 1.08, 1)
    step2_lock = round(entry_prem * 1.06, 1)
    step3_lock = round(entry_prem * 1.12, 1)

    session_tag = "Afternoon" if is_afternoon_session(now_ist) else "Morning"
    trade_obj = {
        "source": "ZING v3.4",
        "is_zing": True,
        "session": session_tag,
        "index": item["name"],
        "symbol": opt_symbol,
        "token": opt_token,
        "exchange": "NFO",
        "lot_size": lot_size,
        "entry": entry_prem,
        "target": target_prem,
        "sl": sl_prem,
        "initial_sl": sl_prem,
        "trail_stage": 0,
        "strategy": " + ".join(matched),
        "entry_time": now_ist.strftime("%H:%M")
    }
    fno["open_trades"].append(trade_obj)
    fno["signals_count"] += 1
    save_daily_state(state)

    icon = "🟢" if chosen_dir == "CE" else "🔴"
    msg = (
        f"{icon} <b>ZING INSTITUTIONAL v3.4 ({session_tag} {entry_tag})</b>\n"
        f"⚡ <b>STRATEGY:</b> {' + '.join(matched)}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📊 <b>Index:</b> {item['name']} (Spot: {spot})\n"
        f"🧭 <b>15m Trend:</b> {trend_15m} | <b>10m ADX:</b> {adx10}\n"
        f"⚡ <b>Buy Option:</b> <code>{opt_symbol}</code> (1 Lot = {lot_size})\n"
        f"💰 <b>Entry Premium:</b> ₹{entry_prem}\n"
        f"🎯 <b>Target (+20%):</b> ₹{target_prem}\n"
        f"🛑 <b>Protected SL (₹{int(FNO_MAX_SL_RUPEES)} Cap):</b> ₹{sl_prem}\n"
        f"🔒 <b>3-Step Ladder:</b> +8% Cost (₹{step1_trig}) → +12% locks +6% (₹{step2_lock}) → +16% locks +12% (₹{step3_lock})\n"
        f"⏰ <b>Candle Time:</b> {candle_hhmm}"
    )
    send_telegram(msg)
    return True

def evaluate_zing_signals(smart_api, item, state):
    now_ist = get_ist_now()
    if now_ist.hour < 9 or (now_ist.hour == 9 and now_ist.minute < 30) or now_ist.hour >= 15:
        return

    allowed, _ = can_zing_take_new_fno_trade(state, now_ist)
    if not allowed:
        return

    fno = state["fno_wallet"]
    if any(t["index"] == item["name"] and t.get("is_zing", True) for t in fno["open_trades"]):
        return

    cd_until = state["index_cooldowns"].get(item["name"])
    if cd_until and now_ist.timestamp() < cd_until:
        return

    df10 = get_candles(smart_api, item["exchange"], item["token"], interval="TEN_MINUTE", days=5)
    if df10 is None or len(df10) < 30:
        return

    df10 = add_indicators(df10)
    curr = df10.iloc[-2]
    prev = df10.iloc[-3]
    mother = df10.iloc[-4]

    candle_date = str(curr["timestamp"])[:10]
    if candle_date != get_today_str():
        return

    alert_key = f"ZING_{item['name']}_{curr['timestamp']}"
    if alert_key in state["sent_alerts"]:
        return

    spot = float(curr["close"])
    adx10 = round(float(curr["adx"]), 1)
    candle_hhmm = str(curr["timestamp"])[11:16]

    # --- A. OPENING RANGE BREAKOUT (ORB: 9:15–9:45 AM High/Low) ---
    orb = get_or_update_orb_levels(df10, item, state)
    after_orb_time = (now_ist.hour > 9) or (now_ist.hour == 9 and now_ist.minute >= 45)
    if orb and after_orb_time and not state.get("orb_taken", {}).get(item["name"], False):
        if spot > orb["high"] and curr["close"] > curr["ema_9"]:
            time.sleep(0.3)
            trend_15m, _ = get_15m_trend(smart_api, item["exchange"], item["token"])
            state["sent_alerts"].add(alert_key)
            state.setdefault("orb_taken", {})[item["name"]] = True
            save_daily_state(state)
            execute_zing_entry(
                smart_api, item, state, "CE",
                [f"ORB Breakout (>{orb['high']})"],
                spot, adx10, trend_15m, candle_hhmm, entry_tag="ORB"
            )
            return
        elif spot < orb["low"] and curr["close"] < curr["ema_9"]:
            time.sleep(0.3)
            trend_15m, _ = get_15m_trend(smart_api, item["exchange"], item["token"])
            state["sent_alerts"].add(alert_key)
            state.setdefault("orb_taken", {})[item["name"]] = True
            save_daily_state(state)
            execute_zing_entry(
                smart_api, item, state, "PE",
                [f"ORB Breakdown (<{orb['low']})"],
                spot, adx10, trend_15m, candle_hhmm, entry_tag="ORB"
            )
            return

    # --- B. HYBRID TREND SIGNALS (ADX > 20, NO Upper Cap) ---
    candle_range = curr["high"] - curr["low"]
    if curr["atr14"] > 0 and candle_range > (2.5 * curr["atr14"]):
        return

    time.sleep(0.35)
    trend_15m, _ = get_15m_trend(smart_api, item["exchange"], item["token"])
    if trend_15m == "NEUTRAL":
        return

    ce_strats = []
    pe_strats = []

    if adx10 >= ADX_MIN_THRESHOLD:
        if curr["st_dir"] == 1 and prev["st_dir"] == -1 and spot > curr["ema_9"] and trend_15m == "BULLISH":
            ce_strats.append("Booming Bulls Supertrend")
        elif curr["st_dir"] == -1 and prev["st_dir"] == 1 and spot < curr["ema_9"] and trend_15m == "BEARISH":
            pe_strats.append("Booming Bulls Supertrend")

        if curr["ema_5"] > curr["ema_9"] and prev["ema_5"] <= prev["ema_9"] and trend_15m == "BULLISH":
            ce_strats.append("Prime Scalper EMA")
        elif curr["ema_5"] < curr["ema_9"] and prev["ema_5"] >= prev["ema_9"] and trend_15m == "BEARISH":
            pe_strats.append("Prime Scalper EMA")

        if curr["ema_9"] > curr["ema_21"] and prev["ema_9"] <= prev["ema_21"] and trend_15m == "BULLISH":
            ce_strats.append("EMA Cross (9/21)")
        elif curr["ema_9"] < curr["ema_21"] and prev["ema_9"] >= prev["ema_21"] and trend_15m == "BEARISH":
            pe_strats.append("EMA Cross (9/21)")

        if (prev["high"] < mother["high"]) and (prev["low"] > mother["low"]):
            if curr["close"] > mother["high"] and trend_15m == "BULLISH":
                ce_strats.append("Inside Candle Breakout")
            elif curr["close"] < mother["low"] and trend_15m == "BEARISH":
                pe_strats.append("Inside Candle Breakout")

    if prev["low"] <= prev["bb_lower"] and curr["close"] > prev["bb_lower"] and curr["rsi"] < 35 and trend_15m == "BULLISH":
        ce_strats.append("Mean Reversion Bollinger")
    elif prev["high"] >= prev["bb_upper"] and curr["close"] < prev["bb_upper"] and curr["rsi"] > 65 and trend_15m == "BEARISH":
        pe_strats.append("Mean Reversion Bollinger")

    chosen_dir = None
    matched = []
    if len(ce_strats) > 0 and len(pe_strats) == 0:
        chosen_dir = "CE"
        matched = ce_strats
    elif len(pe_strats) > 0 and len(ce_strats) == 0:
        chosen_dir = "PE"
        matched = pe_strats

    if not chosen_dir:
        return

    state["sent_alerts"].add(alert_key)
    execute_zing_entry(smart_api, item, state, chosen_dir, matched, spot, adx10, trend_15m, candle_hhmm, entry_tag="10m Entry")

# ================= 6. ON-DEMAND BROKER PARSER (/angel COMMAND ONLY) =================
def parse_broker_message(raw_text):
    text = re.sub(r"^/angel\s*", "", raw_text.strip(), flags=re.IGNORECASE)
    is_alice = ("Trading Idea" in text) or ("Strike Price Name" in text)
    broker_name = "Alice Blue" if is_alice else "Angel One"

    if re.search(r"\bSELL\b", text, re.IGNORECASE) and not re.search(r"\bBUY\b", text, re.IGNORECASE):
        return {"status": "SELL_IGNORED", "broker": broker_name}

    if is_alice:
        opt_alice = re.search(
            r"Strike Price Name\s*[-:]\s*(NIFTY|BANKNIFTY|FINNIFTY)\s*(\d+)\s*(CE|PE)(?:\s+(\d+(?:st|nd|rd|th)?\s+[A-Za-z]+(?:\s+\d{4})?))?",
            text,
            re.IGNORECASE
        )
        ent_m = re.search(r"Entry\s*[-:]\s*₹?\s*([\d.]+)", text, re.IGNORECASE)
        tgt_m = re.search(r"Target\s*[-:]\s*₹?\s*([\d.]+)", text, re.IGNORECASE)
        sl_m = re.search(r"\bSL\s*[-:]\s*₹?\s*([\d.]+)", text, re.IGNORECASE)

        if opt_alice and ent_m and tgt_m and sl_m:
            return {
                "status": "OK",
                "broker": "Alice Blue",
                "is_option": True,
                "index": opt_alice.group(1).upper(),
                "strike": float(opt_alice.group(2)),
                "opt_type": opt_alice.group(3).upper(),
                "expiry_hint": opt_alice.group(4),
                "entry": float(ent_m.group(1)),
                "target": float(tgt_m.group(1)),
                "sl": float(sl_m.group(1))
            }

        if re.search(r"\bBUY\b", text, re.IGNORECASE):
            sym_m = re.search(r"Strike Price Name\s*[-:]\s*([A-Z0-9&-]+)", text, re.IGNORECASE)
            if sym_m and ent_m and tgt_m and sl_m:
                return {
                    "status": "OK",
                    "broker": "Alice Blue",
                    "is_option": False,
                    "symbol": sym_m.group(1).upper().strip(),
                    "entry": float(ent_m.group(1)),
                    "target": float(tgt_m.group(1)),
                    "sl": float(sl_m.group(1))
                }
            return {"status": "PARSE_FAILED", "broker": "Alice Blue"}
        return {"status": "NO_BUY"}

    if not re.search(r"\bBUY\b", text, re.IGNORECASE):
        return {"status": "NO_BUY"}

    opt_m = re.search(
        r"Buy:\s*(NIFTY|BANKNIFTY|FINNIFTY)\s*\((\d+\s+[A-Za-z]+\s+\d+)\s+(CE|PE)\s+([\d.]+)\)",
        text,
        re.IGNORECASE
    )
    rec_m = re.search(r"Recommended Price:\s*₹?\s*([\d.]+)(?:\s*-\s*₹?\s*([\d.]+))?", text, re.IGNORECASE)
    sl_m = re.search(r"Stop Loss:\s*₹?\s*([\d.]+)", text, re.IGNORECASE)
    tgt_m = re.search(r"Target Price:\s*₹?\s*([\d.]+)", text, re.IGNORECASE)

    if opt_m and rec_m and sl_m and tgt_m:
        entry_val = float(rec_m.group(2)) if rec_m.group(2) else float(rec_m.group(1))
        return {
            "status": "OK",
            "broker": "Angel One",
            "is_option": True,
            "index": opt_m.group(1).upper(),
            "expiry_hint": opt_m.group(2),
            "opt_type": opt_m.group(3).upper(),
            "strike": float(opt_m.group(4)),
            "entry": entry_val,
            "sl": float(sl_m.group(1)),
            "target": float(tgt_m.group(1))
        }

    eq_m = re.search(r"Buy:\s*([A-Z0-9&-]+)\s+Recommended Price:", text, re.IGNORECASE)
    if eq_m and rec_m and sl_m and tgt_m:
        entry_val = float(rec_m.group(2)) if rec_m.group(2) else float(rec_m.group(1))
        return {
            "status": "OK",
            "broker": "Angel One",
            "is_option": False,
            "symbol": eq_m.group(1).upper().strip(),
            "entry": entry_val,
            "sl": float(sl_m.group(1)),
            "target": float(tgt_m.group(1))
        }

    return {"status": "PARSE_FAILED", "broker": broker_name}

def handle_on_demand_broker_call(smart_api, raw_text, state):
    now_ist = get_ist_now()
    parsed = parse_broker_message(raw_text)
    st = parsed["status"]

    if st == "NO_BUY":
        send_telegram("⚠️ <b>On-Demand Check:</b> No valid BUY call detected in your message.")
        return
    if st == "SELL_IGNORED":
        send_telegram(f"ℹ️ <b>{parsed['broker']} Intraday SELL Call ignored</b> (Bot takes BUY calls only).")
        return
    if st == "PARSE_FAILED":
        send_telegram(f"⚠️ <b>{parsed['broker']} Parse Failed:</b> Supported: NIFTY/BANKNIFTY/FINNIFTY Options or NSE Stocks with Entry, SL & Target.")
        return

    if now_ist.hour < 9 or (now_ist.hour == 9 and now_ist.minute < 15) or now_ist.hour >= 15:
        send_telegram(f"⏰ <b>{parsed['broker']} Call Ignored:</b> Outside 9:15 AM – 3:00 PM market window.")
        return

    if parsed["is_option"]:
        fno = state["fno_wallet"]
        if fno.get("broker_calls_taken", 0) >= MAX_ON_DEMAND_BROKER_FNO:
            send_telegram(f"🛡️ <b>On-Demand Broker Quota Full:</b> Already took {MAX_ON_DEMAND_BROKER_FNO}/{MAX_ON_DEMAND_BROKER_FNO} broker F&O calls today.")
            return

        idx_code = parsed["index"]
        idx_map = {
            "NIFTY": ("NIFTY 50", 65),
            "BANKNIFTY": ("BANK NIFTY", 30),
            "FINNIFTY": ("FINNIFTY", 60)
        }
        idx_name, lot_size = idx_map.get(idx_code, (idx_code, 65))

        if any(t["index"] == idx_name and not t.get("is_zing", True) for t in fno["open_trades"]):
            send_telegram(f"⏳ <b>On-Demand Call Skipped:</b> Already have an OPEN broker trade on {idx_name}.")
            return

        opt_symbol, opt_token = find_option_contract(
            idx_code, parsed["strike"], parsed["opt_type"], expiry_hint=parsed.get("expiry_hint")
        )
        if not opt_symbol:
            send_telegram(f"⚠️ <b>{parsed['broker']} Option Contract Not Found:</b> {idx_code} {int(parsed['strike'])} {parsed['opt_type']}")
            return

        try:
            ltp = get_ltp(smart_api, "NFO", opt_symbol, opt_token)
        except Exception as e:
            send_telegram(f"⚠️ <b>{parsed['broker']} LTP API Error:</b> <code>{opt_symbol}</code> — {e}")
            return
        if not ltp:
            send_telegram(f"⚠️ <b>{parsed['broker']} LTP Fetch Failed:</b> <code>{opt_symbol}</code> (Retry once)")
            return

        if not (parsed["sl"] < ltp < parsed["target"]):
            send_telegram(f"🚫 <b>{parsed['broker']} Call Rejected:</b> <code>{opt_symbol}</code> live ₹{ltp} is outside SL ₹{parsed['sl']} – Target ₹{parsed['target']}.")
            return

        # v3.4 Guard: Prevent accepting calls when 15m candle API returns NEUTRAL / ADX 0.0
        idx_token_map = {"NIFTY": "99926000", "BANKNIFTY": "99926009", "FINNIFTY": "99926037"}
        idx_tok = idx_token_map.get(idx_code)
        trend_note = ""
        if idx_tok:
            t15, adx15 = get_15m_trend(smart_api, "NSE", idx_tok)
            if t15 == "NEUTRAL" or adx15 == 0.0:
                send_telegram(f"⚠️ <b>{parsed['broker']} Trend Check Skipped (API Delay):</b> 15m candle data unavailable (NEUTRAL / ADX 0.0). Please resend <code>/angel</code> in 10 seconds.")
                return
            expected_t = "BULLISH" if parsed["opt_type"] == "CE" else "BEARISH"
            if t15 != expected_t:
                send_telegram(f"🚫 <b>{parsed['broker']} Call Rejected by 15m Trend!</b>\n<code>{opt_symbol}</code> wants {expected_t}, but {idx_code} 15m Trend is {t15} (ADX: {adx15}).")
                return
            trend_note = f"\n🧭 <b>15m Trend Confirmed:</b> {t15} (ADX: {adx15})"

        max_sl_pts = FNO_MAX_SL_RUPEES / lot_size
        capped_sl = round(max(parsed["sl"], ltp - max_sl_pts), 1)
        session_tag = "Afternoon" if is_afternoon_session(now_ist) else "Morning"

        trade_obj = {
            "source": f"{parsed['broker']} (On-Demand)",
            "is_zing": False,
            "session": session_tag,
            "index": idx_name,
            "symbol": opt_symbol,
            "token": opt_token,
            "exchange": "NFO",
            "lot_size": lot_size,
            "entry": ltp,
            "target": parsed["target"],
            "sl": capped_sl,
            "initial_sl": capped_sl,
            "trail_stage": 0,
            "strategy": f"{parsed['broker']} On-Demand Call",
            "entry_time": now_ist.strftime("%H:%M")
        }
        fno["open_trades"].append(trade_obj)
        fno["broker_calls_taken"] = fno.get("broker_calls_taken", 0) + 1
        save_daily_state(state)
        send_telegram(
            f"🟢 <b>ON-DEMAND {parsed['broker'].upper()} CALL ACCEPTED ({fno['broker_calls_taken']}/{MAX_ON_DEMAND_BROKER_FNO})</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"⚡ <b>Option:</b> <code>{opt_symbol}</code> (Lot: {lot_size}){trend_note}\n"
            f"💰 <b>Live Entry:</b> ₹{ltp} | 🎯 <b>Target:</b> ₹{parsed['target']} | 🛑 <b>SL:</b> ₹{capped_sl}\n"
            f"ℹ️ <i>Isolated quota — ZING Strategy SL shield unaffected.</i>"
        )
        return

    # On-Demand Equity Stock Call
    eq_w = state["equity_wallet"]
    if eq_w["sl_count"] >= MAX_DAILY_EQUITY_SL:
        send_telegram(f"🛡️ <b>{parsed['broker']} Equity Call Blocked:</b> Daily 3/3 Equity SL Shield Active.")
        return

    sym = parsed["symbol"]
    if any(t["symbol"].startswith(sym) for t in eq_w["open_trades"]):
        send_telegram(f"⏳ <b>{parsed['broker']} Equity Skipped:</b> {sym} already OPEN.")
        return

    eq_symbol, eq_token = find_equity_token(sym)
    if not eq_symbol:
        send_telegram(f"⚠️ <b>{parsed['broker']} Stock Not Found on NSE:</b> {sym}")
        return

    trend_15m, adx15 = get_15m_trend(smart_api, "NSE", eq_token)
    if trend_15m == "NEUTRAL" or adx15 == 0.0:
        send_telegram(f"⚠️ <b>{parsed['broker']} Equity Trend Check Skipped (API Delay):</b> Please resend in 10 seconds.")
        return
    if trend_15m == "BEARISH":
        send_telegram(f"🚫 <b>{parsed['broker']} Equity Call Rejected by ZING Filter!</b>\n{sym} 15m Trend is BEARISH 🔴 (ADX: {adx15})")
        return

    time.sleep(0.3)
    try:
        ltp = get_ltp(smart_api, "NSE", eq_symbol, eq_token)
    except Exception as e:
        send_telegram(f"⚠️ <b>{parsed['broker']} LTP API Error:</b> <code>{eq_symbol}</code> — {e}")
        return
    if not ltp:
        send_telegram(f"⚠️ <b>{parsed['broker']} LTP Fetch Failed:</b> <code>{eq_symbol}</code> (Retry once)")
        return

    if not (parsed["sl"] < ltp < parsed["target"]):
        send_telegram(f"🚫 <b>{parsed['broker']} Equity Skipped:</b> <code>{eq_symbol}</code> live ₹{ltp} outside SL ₹{parsed['sl']} – Target ₹{parsed['target']}.")
        return

    risk_per_share = max(ltp - parsed["sl"], 1.0)
    qty = max(1, int(EQUITY_RISK_PER_TRADE // risk_per_share))
    if qty * ltp > eq_w["capital"]:
        qty = max(1, int(eq_w["capital"] // ltp))

    trade_obj = {
        "source": parsed["broker"],
        "symbol": eq_symbol,
        "token": eq_token,
        "exchange": "NSE",
        "qty": qty,
        "entry": ltp,
        "target": parsed["target"],
        "sl": parsed["sl"],
        "entry_time": now_ist.strftime("%H:%M")
    }
    eq_w["open_trades"].append(trade_obj)
    eq_w["calls_count"] += 1
    save_daily_state(state)

    send_telegram(
        f"📈 <b>ON-DEMAND EQUITY CALL EXECUTED ({parsed['broker']})</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🏢 <b>Stock:</b> <code>{eq_symbol}</code> | <b>Qty:</b> {qty}\n"
        f"🧭 <b>15m Trend:</b> {trend_15m} 🟢 (ADX: {adx15})\n"
        f"💰 <b>Live Entry:</b> ₹{ltp} | 🎯 <b>Target:</b> ₹{parsed['target']} | 🛑 <b>SL:</b> ₹{parsed['sl']}"
    )

# ================= 7. LIVE POSITION & TRAILING LADDER MONITOR =================
def monitor_open_positions(smart_api, state):
    now_ist = get_ist_now()
    state_changed = False

    fno = state["fno_wallet"]
    remaining_fno = []
    for t in fno["open_trades"]:
        time.sleep(0.25)
        ltp = get_ltp(smart_api, t["exchange"], t["symbol"], t["token"])
        if ltp is None:
            remaining_fno.append(t)
            continue

        entry = t["entry"]
        lot = t["lot_size"]
        pct_gain = ((ltp - entry) / entry) * 100.0

        if pct_gain >= 16.0 and t["trail_stage"] < 3:
            t["trail_stage"] = 3
            t["sl"] = round(entry * 1.12, 1)
            state_changed = True
            send_telegram(f"🔒 <b>F&O STEP-3 TRAIL LOCKED (+12%):</b> <code>{t['symbol']}</code> SL raised to ₹{t['sl']}")
        elif pct_gain >= 12.0 and t["trail_stage"] < 2:
            t["trail_stage"] = 2
            t["sl"] = round(entry * 1.06, 1)
            state_changed = True
            send_telegram(f"🔒 <b>F&O STEP-2 TRAIL LOCKED (+6%):</b> <code>{t['symbol']}</code> SL raised to ₹{t['sl']}")
        elif pct_gain >= 8.0 and t["trail_stage"] < 1:
            t["trail_stage"] = 1
            t["sl"] = round(entry, 1)
            state_changed = True
            send_telegram(f"🛡️ <b>F&O COST-TO-COST SHIELD ACTIVATED:</b> <code>{t['symbol']}</code> SL moved to ₹{t['sl']}")

        exit_reason = None
        exit_price = ltp
        if ltp >= t["target"]:
            exit_reason = "TARGET"
        elif ltp <= t["sl"]:
            if t["trail_stage"] >= 2:
                exit_reason = "TRAIL_PROFIT"
            elif t["trail_stage"] == 1:
                exit_reason = "COST_EXIT"
            else:
                exit_reason = "STOP_LOSS"

        if exit_reason:
            pts = round(exit_price - entry, 2)
            pnl = round(pts * lot, 2)
            fno["closed_pnl"] = round(fno["closed_pnl"] + pnl, 2)
            fno["capital"] = round(fno["capital"] + pnl, 2)
            if not is_afternoon_session(now_ist):
                fno["morning_pnl"] = round(fno.get("morning_pnl", 0.0) + pnl, 2)
            state_changed = True

            is_zing_trade = t.get("is_zing", True)
            t_rec = dict(t)
            t_rec["exit"] = exit_price
            t_rec["pnl"] = pnl
            t_rec["status"] = exit_reason
            t_rec["exit_time"] = now_ist.strftime("%H:%M")
            fno["trade_history"].append(t_rec)

            if exit_reason == "TARGET":
                fno["target_count"] += 1
                send_telegram(f"🎯 <b>F&O TARGET HIT (+₹{pts} | +₹{pnl})</b>\n<code>{t['symbol']}</code> [{t['source']}] touched ₹{exit_price}")
            elif exit_reason == "TRAIL_PROFIT":
                fno["trail_count"] += 1
                send_telegram(f"💰 <b>F&O TRAILING PROFIT LOCKED (+₹{pts} | +₹{pnl})</b>\n<code>{t['symbol']}</code> [{t['source']}] exited at ₹{exit_price}")
            elif exit_reason == "COST_EXIT":
                fno["cost_count"] += 1
                send_telegram(f"🛡️ <b>F&O COST-TO-COST SHIELD EXIT (₹{pts} | ₹{pnl})</b>\n<code>{t['symbol']}</code> [{t['source']}] exited safely at ₹{exit_price}")
            else:
                if is_zing_trade:
                    fno["sl_count"] += 1
                    if is_afternoon_session(now_ist):
                        fno["afternoon_sl_count"] = fno.get("afternoon_sl_count", 0) + 1
                    state["index_cooldowns"][t["index"]] = (now_ist + timedelta(minutes=ZING_COOLDOWN_MINS)).timestamp()
                    allowed_next, shield_status = can_zing_take_new_fno_trade(state, now_ist)
                    send_telegram(
                        f"🛑 <b>ZING F&O STOP LOSS HIT (₹{pts} | ₹{pnl}) [Total ZING SL: {fno['sl_count']}/{AFTERNOON_MAX_TOTAL_SL}]</b>\n"
                        f"<code>{t['symbol']}</code> touched ₹{exit_price}\n"
                        f"⏳ {ZING_COOLDOWN_MINS}-Min Cooldown active | Status: {shield_status}"
                    )
                else:
                    fno["broker_sl_count"] = fno.get("broker_sl_count", 0) + 1
                    send_telegram(
                        f"🛑 <b>ON-DEMAND BROKER SL HIT (₹{pts} | ₹{pnl})</b>\n"
                        f"<code>{t['symbol']}</code> [{t['source']}] touched ₹{exit_price}\n"
                        f"ℹ️ <i>ZING Strategy SL quota unaffected.</i>"
                    )
        else:
            remaining_fno.append(t)

    fno["open_trades"] = remaining_fno

    eq_w = state["equity_wallet"]
    remaining_eq = []
    for t in eq_w["open_trades"]:
        time.sleep(0.25)
        ltp = get_ltp(smart_api, t["exchange"], t["symbol"], t["token"])
        if ltp is None:
            remaining_eq.append(t)
            continue

        exit_reason = None
        if ltp >= t["target"]:
            exit_reason = "TARGET"
        elif ltp <= t["sl"]:
            exit_reason = "STOP_LOSS"

        if exit_reason:
            pnl = round((ltp - t["entry"]) * t["qty"], 2)
            eq_w["closed_pnl"] = round(eq_w["closed_pnl"] + pnl, 2)
            eq_w["capital"] = round(eq_w["capital"] + pnl, 2)
            state_changed = True

            t_rec = dict(t)
            t_rec["exit"] = ltp
            t_rec["pnl"] = pnl
            t_rec["status"] = exit_reason
            t_rec["exit_time"] = now_ist.strftime("%H:%M")
            eq_w["trade_history"].append(t_rec)

            if exit_reason == "TARGET":
                eq_w["target_count"] += 1
                send_telegram(f"🎯 <b>EQUITY TARGET HIT (+₹{pnl})</b>\n<code>{t['symbol']}</code> (Qty: {t['qty']}) touched ₹{ltp}")
            else:
                eq_w["sl_count"] += 1
                send_telegram(f"🛑 <b>EQUITY STOP LOSS HIT (₹{pnl}) [{eq_w['sl_count']}/{MAX_DAILY_EQUITY_SL} Daily SL]</b>\n<code>{t['symbol']}</code> touched ₹{ltp}")
        else:
            remaining_eq.append(t)

    eq_w["open_trades"] = remaining_eq

    if state_changed:
        save_daily_state(state)

# ================= 8. TELEGRAM COMMANDS LISTENER =================
def process_telegram_updates(smart_api, state):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
    params = {"offset": state["last_update_id"] + 1, "timeout": 2}
    try:
        res = requests.get(url, params=params, timeout=10).json()
    except Exception:
        return

    if not res.get("ok"):
        return

    for upd in res.get("result", []):
        state["last_update_id"] = upd["update_id"]
        save_daily_state(state)

        if upd.get("channel_post"):
            continue

        msg = upd.get("message")
        if not msg:
            continue
        chat_id = str(msg.get("chat", {}).get("id", ""))
        if chat_id != TELEGRAM_CHAT_ID:
            continue

        text = msg.get("text", "").strip()
        if not text:
            continue

        if text.lower().startswith("/angel"):
            handle_on_demand_broker_call(smart_api, text, state)
            continue

        cmd = text.split()[0].lower()

        if cmd == "/status":
            now_ist = get_ist_now()
            allowed, shield_note = can_zing_take_new_fno_trade(state, now_ist)
            lines = ["📊 <b>LIVE MARKET STATUS (v3.4 ORB + Hybrid Trend)</b>", "━━━━━━━━━━━━━━━━━━━━"]
            for idx, item in enumerate(WATCHLIST):
                if idx > 0:
                    time.sleep(0.7)
                df10 = get_candles(smart_api, item["exchange"], item["token"], interval="TEN_MINUTE", days=5)
                time.sleep(0.5)
                trend_15m, _ = get_15m_trend(smart_api, item["exchange"], item["token"])
                orb = state.get("orb_levels", {}).get(item["name"])
                orb_txt = f" | ORB: {orb['low']}–{orb['high']}" if orb else " | ORB: Pending 9:45"
                if df10 is not None and len(df10) > 25:
                    df10 = add_indicators(df10)
                    last = df10.iloc[-2]
                    spot = round(float(last["close"]), 2)
                    adx10 = round(float(last["adx"]), 1)
                    t_icon = "🟢" if trend_15m == "BULLISH" else "🔴"
                    lines.append(f"🔹 <b>{item['name']}</b> (Lot: {item['lot_size']}): {spot}\n   15m Trend: {trend_15m} {t_icon} | 10m ADX: {adx10}{orb_txt}")
            lines.append(f"\n🛡️ <b>Shield Status:</b> {shield_note}")
            lines.append(f"📲 <b>Broker Calls:</b> Watchlist Only (Send <code>/angel &lt;call&gt;</code> anytime)")
            send_telegram("\n".join(lines))

        elif cmd == "/virtual":
            fno = state["fno_wallet"]
            run_pnl = 0.0
            for t in fno["open_trades"]:
                ltp = get_ltp(smart_api, t["exchange"], t["symbol"], t["token"])
                if ltp:
                    run_pnl += (ltp - t["entry"]) * t["lot_size"]
            net = round(fno["closed_pnl"] + run_pnl, 2)
            bal = round(FNO_START_CAPITAL + net, 2)
            send_telegram(
                f"💼 <b>F&O PAPER TRADING WALLET (1 Lot)</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"🏦 Starting Capital: ₹{FNO_START_CAPITAL:,.2f}\n"
                f"🌅 Morning Session P&L: ₹{fno.get('morning_pnl', 0.0):,.2f}\n"
                f"✅ Total Closed P&L: ₹{fno['closed_pnl']:,.2f}\n"
                f"⏳ Running Trades P&L: ₹{run_pnl:,.2f}\n"
                f"📈 Net F&O P&L: {'+' if net>=0 else ''}₹{net:,.2f}\n"
                f"💰 Current Balance: ₹{bal:,.2f}"
            )

        elif cmd == "/equity":
            eq_w = state["equity_wallet"]
            run_pnl = 0.0
            for t in eq_w["open_trades"]:
                ltp = get_ltp(smart_api, t["exchange"], t["symbol"], t["token"])
                if ltp:
                    run_pnl += (ltp - t["entry"]) * t["qty"]
            net = round(eq_w["closed_pnl"] + run_pnl, 2)
            bal = round(EQUITY_START_CAPITAL + net, 2)
            send_telegram(
                f"📈 <b>EQUITY STOCK CALLS WALLET (On-Demand)</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"🏦 Starting Capital: ₹{EQUITY_START_CAPITAL:,.2f}\n"
                f"📌 Total Calls Taken: {eq_w['calls_count']} (🎯 Targets: {eq_w['target_count']} | 🛑 SL: {eq_w['sl_count']}/{MAX_DAILY_EQUITY_SL})\n"
                f"✅ Closed Calls P&L: ₹{eq_w['closed_pnl']:,.2f}\n"
                f"⏳ Running Calls P&L: ₹{run_pnl:,.2f}\n"
                f"📈 Net Equity P&L: {'+' if net>=0 else ''}₹{net:,.2f}\n"
                f"💰 Current Balance: ₹{bal:,.2f}"
            )

        elif cmd == "/pnl":
            fno = state["fno_wallet"]
            eq_w = state["equity_wallet"]
            comb = round(fno["closed_pnl"] + eq_w["closed_pnl"], 2)
            send_telegram(
                f"🏆 <b>TODAY'S COMBINED PERFORMANCE (v3.4)</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"💼 <b>F&O Wallet P&L:</b> {'+' if fno['closed_pnl']>=0 else ''}₹{fno['closed_pnl']:,.2f}\n"
                f"   (ZING Signals: {fno['signals_count']} | On-Demand Broker: {fno.get('broker_calls_taken', 0)}/{MAX_ON_DEMAND_BROKER_FNO})\n"
                f"   (🎯 {fno['target_count']} | 💰 {fno['trail_count']} | 🛡️ {fno['cost_count']} | 🛑 ZING SL: {fno['sl_count']}/{AFTERNOON_MAX_TOTAL_SL})\n"
                f"📈 <b>Equity Stock Calls P&L:</b> {'+' if eq_w['closed_pnl']>=0 else ''}₹{eq_w['closed_pnl']:,.2f}\n"
                f"   (Calls: {eq_w['calls_count']} | 🎯 {eq_w['target_count']} | 🛑 {eq_w['sl_count']})\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"🌟 <b>TOTAL COMBINED P&L:</b> {'+' if comb>=0 else ''}₹{comb:,.2f}"
            )

        elif cmd == "/open":
            fno = state["fno_wallet"]["open_trades"]
            eq_w = state["equity_wallet"]["open_trades"]
            if not fno and not eq_w:
                send_telegram("📭 No OPEN trades in F&O or Equity right now.")
            else:
                out = ["📂 <b>ACTIVE OPEN POSITIONS</b>", "━━━━━━━━━━━━━━━━━━━━"]
                for t in fno:
                    ltp = get_ltp(smart_api, t["exchange"], t["symbol"], t["token"]) or t["entry"]
                    pnl = round((ltp - t["entry"]) * t["lot_size"], 2)
                    out.append(f"🔹 [{t['source']}] <code>{t['symbol']}</code> | Entry: ₹{t['entry']} | LTP: ₹{ltp} | SL: ₹{t['sl']} | P&L: ₹{pnl}")
                for t in eq_w:
                    ltp = get_ltp(smart_api, t["exchange"], t["symbol"], t["token"]) or t["entry"]
                    pnl = round((ltp - t["entry"]) * t["qty"], 2)
                    out.append(f"🔹 [EQ] <code>{t['symbol']}</code> (Qty: {t['qty']}) | Entry: ₹{t['entry']} | LTP: ₹{ltp} | SL: ₹{t['sl']} | P&L: ₹{pnl}")
                send_telegram("\n".join(out))

        elif cmd == "/closeall":
            now_str = get_ist_now().strftime("%H:%M")
            fno = state["fno_wallet"]
            for t in fno["open_trades"]:
                ltp = get_ltp(smart_api, t["exchange"], t["symbol"], t["token"]) or t["entry"]
                pnl = round((ltp - t["entry"]) * t["lot_size"], 2)
                fno["closed_pnl"] = round(fno["closed_pnl"] + pnl, 2)
                fno["capital"] = round(fno["capital"] + pnl, 2)
                t.update({"exit": ltp, "pnl": pnl, "status": "MANUAL_EXIT", "exit_time": now_str})
                fno["trade_history"].append(t)
            fno["open_trades"] = []

            eq_w = state["equity_wallet"]
            for t in eq_w["open_trades"]:
                ltp = get_ltp(smart_api, t["exchange"], t["symbol"], t["token"]) or t["entry"]
                pnl = round((ltp - t["entry"]) * t["qty"], 2)
                eq_w["closed_pnl"] = round(eq_w["closed_pnl"] + pnl, 2)
                eq_w["capital"] = round(eq_w["capital"] + pnl, 2)
                t.update({"exit": ltp, "pnl": pnl, "status": "MANUAL_EXIT", "exit_time": now_str})
                eq_w["trade_history"].append(t)
            eq_w["open_trades"] = []
            save_daily_state(state)
            send_telegram("🛑 All OPEN F&O and Equity paper positions squared off manually.")

# ================= 9. EOD SQUARE-OFF & EXCEL GENERATOR =================
def generate_eod_report(smart_api, state):
    now_str = "15:30"
    fno = state["fno_wallet"]
    for t in fno["open_trades"]:
        ltp = get_ltp(smart_api, t["exchange"], t["symbol"], t["token"]) or t["entry"]
        pnl = round((ltp - t["entry"]) * t["lot_size"], 2)
        fno["closed_pnl"] = round(fno["closed_pnl"] + pnl, 2)
        fno["capital"] = round(fno["capital"] + pnl, 2)
        t.update({"exit": ltp, "pnl": pnl, "status": "EOD_EXIT", "exit_time": now_str})
        fno["trade_history"].append(t)
    fno["open_trades"] = []

    eq_w = state["equity_wallet"]
    for t in eq_w["open_trades"]:
        ltp = get_ltp(smart_api, t["exchange"], t["symbol"], t["token"]) or t["entry"]
        pnl = round((ltp - t["entry"]) * t["qty"], 2)
        eq_w["closed_pnl"] = round(eq_w["closed_pnl"] + pnl, 2)
        eq_w["capital"] = round(eq_w["capital"] + pnl, 2)
        t.update({"exit": ltp, "pnl": pnl, "status": "EOD_EXIT", "exit_time": now_str})
        eq_w["trade_history"].append(t)
    eq_w["open_trades"] = []
    save_daily_state(state)

    comb_pnl = round(fno["closed_pnl"] + eq_w["closed_pnl"], 2)
    summary_msg = (
        f"📊 <b>FINSIDE ZING v3.4 - DUAL-WALLET EOD REPORT</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"💼 <b>F&O Wallet (₹1L):</b> {'+' if fno['closed_pnl']>=0 else ''}₹{fno['closed_pnl']:,.2f} (Balance: ₹{fno['capital']:,.2f})\n"
        f"- ZING Signals: {fno['signals_count']} | On-Demand Broker: {fno.get('broker_calls_taken', 0)}\n"
        f"- 🎯 {fno['target_count']} | 💰 {fno['trail_count']} | 🛡️ {fno['cost_count']} | 🛑 ZING SL: {fno['sl_count']}\n\n"
        f"📈 <b>Equity Wallet (₹1L):</b> {'+' if eq_w['closed_pnl']>=0 else ''}₹{eq_w['closed_pnl']:,.2f} (Balance: ₹{eq_w['capital']:,.2f})\n"
        f"- Stock Calls: {eq_w['calls_count']} | 🎯 {eq_w['target_count']} | 🛑 {eq_w['sl_count']}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🌟 <b>COMBINED DAY P&L:</b> {'+' if comb_pnl>=0 else ''}₹{comb_pnl:,.2f}\n"
        f"🛑 Scanner Stopped for the Day."
    )
    send_telegram(summary_msg)

    excel_name = f"FINSIDE_ZING_v3.4_{get_today_str()}.xlsx"
    try:
        with pd.ExcelWriter(excel_name, engine="openpyxl") as writer:
            df_sum = pd.DataFrame([
                {"Wallet": "F&O Paper Wallet", "Start Capital": FNO_START_CAPITAL, "Day P&L": fno["closed_pnl"], "End Balance": fno["capital"], "Total Trades": fno["signals_count"] + fno.get("broker_calls_taken", 0)},
                {"Wallet": "Equity Calls Wallet", "Start Capital": EQUITY_START_CAPITAL, "Day P&L": eq_w["closed_pnl"], "End Balance": eq_w["capital"], "Total Trades": eq_w["calls_count"]},
                {"Wallet": "COMBINED TOTAL", "Start Capital": FNO_START_CAPITAL + EQUITY_START_CAPITAL, "Day P&L": comb_pnl, "End Balance": fno["capital"] + eq_w["capital"], "Total Trades": fno["signals_count"] + fno.get("broker_calls_taken", 0) + eq_w["calls_count"]}
            ])
            df_sum.to_excel(writer, sheet_name="Summary", index=False)

            df_fno = pd.DataFrame(fno["trade_history"]) if fno["trade_history"] else pd.DataFrame([{"Info": "No F&O Trades Today"}])
            df_fno.to_excel(writer, sheet_name="FnO_Trades", index=False)

            df_eq = pd.DataFrame(eq_w["trade_history"]) if eq_w["trade_history"] else pd.DataFrame([{"Info": "No Equity Calls Today"}])
            df_eq.to_excel(writer, sheet_name="Equity_Calls", index=False)

        caption = (
            f"📥 FINSIDE ZING v3.4 EOD Final Excel Report ({get_today_str()})\n"
            f"💼 F&O P&L: ₹{fno['closed_pnl']:,.2f} | 📈 Equity P&L: ₹{eq_w['closed_pnl']:,.2f}"
        )
        send_telegram_document(excel_name, caption=caption)
    except Exception as e:
        print("Excel Generation Error:", e)

# ================= 10. MAIN EXECUTION LOOP =================
def run_bot():
    now_ist = get_ist_now()
    if now_ist.weekday() >= 5:
        print("Weekend - Market Closed.")
        return

    if now_ist.hour > 15 or (now_ist.hour == 15 and now_ist.minute >= 35):
        print(f"After Market Hours ({now_ist.strftime('%H:%M')}) - Exiting cleanly without empty EOD.")
        return

    state = load_daily_state()
    smart_api = connect_angel()
    load_scrip_master()

    send_telegram(
        f"🚀 <b>FINSIDE ZING Institutional v3.4 Active!</b>\n"
        f"⚡ <b>New Engines:</b> ORB (9:15–9:45 AM Breakout) + Hybrid Trend (ADX ≥ 20, No Upper Cap)\n"
        f"🛡️ <b>Smart 2+1 & Profit-Lock:</b> 2 Morning SL + 1 Afternoon SL (Locks at 1 SL if Morning Profit ≥ ₹1,500)\n"
        f"🔒 <b>API Guard:</b> On-demand <code>/angel</code> rejects stale NEUTRAL/ADX 0.0 checks"
    )

    last_scan_min = -1
    while True:
        try:
            now_ist = get_ist_now()

            if now_ist.hour > 15 or (now_ist.hour == 15 and now_ist.minute >= 30):
                generate_eod_report(smart_api, state)
                break

            process_telegram_updates(smart_api, state)
            monitor_open_positions(smart_api, state)

            if now_ist.minute != last_scan_min:
                last_scan_min = now_ist.minute
                for idx, item in enumerate(WATCHLIST):
                    if idx > 0:
                        time.sleep(0.5)
                    evaluate_zing_signals(smart_api, item, state)

            time.sleep(5)

        except Exception as e:
            print("Main Loop / Session Error - Reconnecting Angel SmartAPI:", e)
            time.sleep(6)
            try:
                smart_api = connect_angel()
                print("Angel SmartAPI Reconnected Successfully.")
            except Exception as re_err:
                print("Reconnect Failed:", re_err)

if __name__ == "__main__":
    run_bot()
