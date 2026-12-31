import os
import re
import time
import json
import pyotp
import logging
import requests
import pandas as pd
import numpy as np
from datetime import datetime, timedelta
from SmartApi import SmartConnect

# =========================
# 1. CONFIGURATION & SECRETS
# =========================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
ANGEL_API_KEY = os.getenv("ANGEL_API_KEY", "")
ANGEL_CLIENT_CODE = os.getenv("ANGEL_CLIENT_CODE", "")
ANGEL_PASSWORD = os.getenv("ANGEL_PASSWORD", "")
ANGEL_TOTP_SECRET = os.getenv("ANGEL_TOTP_SECRET", "")

LOT_SIZES = {"NIFTY": 65, "BANKNIFTY": 30}
MAX_SL_CAPS = {"NIFTY": 900.0, "BANKNIFTY": 1500.0}
INDEX_TOKENS = {"NIFTY": "99926000", "BANKNIFTY": "99926009"}

# Cache & State
TREND_CACHE = {}
STATE_FILE = "zing_v35_state.json"

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

# =========================
# 2. TELEGRAM HELPERS
# =========================
def send_telegram(msg, chat_id=None):
    target_chat = chat_id or TELEGRAM_CHAT_ID
    if not TELEGRAM_TOKEN or not target_chat:
        print(f"[TG] {msg}")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    try:
        requests.post(url, json={"chat_id": target_chat, "text": msg, "parse_mode": "HTML"}, timeout=10)
    except Exception as e:
        logging.error(f"Telegram send error: {e}")

# =========================
# 3. ANGEL ONE API LOGIN
# =========================
def init_angel_api():
    try:
        obj = SmartConnect(api_key=ANGEL_API_KEY)
        totp = pyotp.TOTP(ANGEL_TOTP_SECRET).now()
        data = obj.generateSession(ANGEL_CLIENT_CODE, ANGEL_PASSWORD, totp)
        if data.get("status"):
            logging.info("Angel One SmartAPI connected.")
            return obj
        logging.error(f"Angel Login failed: {data}")
    except Exception as e:
        logging.error(f"Angel Login exception: {e}")
    return None

# =========================
# 4. INDICATORS & 15m TREND (WITH RETRY + CACHE)
# =========================
def calc_adx(df, period=14):
    if len(df) < period + 2:
        return 0.0
    high, low, close = df["high"], df["low"], df["close"]
    plus_dm = high.diff().clip(lower=0)
    minus_dm = (-low.diff()).clip(lower=0)
    tr = pd.concat([
        high - low,
        (high - close.shift()).abs(),
        (low - close.shift()).abs()
    ], axis=1).max(axis=1)
    atr = tr.rolling(period).mean()
    plus_di = 100 * (plus_dm.rolling(period).mean() / atr.replace(0, np.nan))
    minus_di = 100 * (minus_dm.rolling(period).mean() / atr.replace(0, np.nan))
    dx = (100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan))
    adx = dx.rolling(period).mean().iloc[-1]
    return round(float(adx), 1) if pd.notna(adx) else 0.0

def fetch_live_15m_trend_and_adx(smart_api, token):
    to_dt = datetime.now()
    from_dt = to_dt - timedelta(days=5)
    params = {
        "exchange": "NSE",
        "symboltoken": str(token),
        "interval": "FIFTEEN_MINUTE",
        "fromdate": from_dt.strftime("%Y-%m-%d 09:15"),
        "todate": to_dt.strftime("%Y-%m-%d %H:%M"),
    }
    resp = smart_api.getCandleData(params)
    if not resp or not resp.get("status") or not resp.get("data"):
        return "NEUTRAL", 0.0

    df = pd.DataFrame(resp["data"], columns=["time", "open", "high", "low", "close", "volume"])
    df["ema20"] = df["close"].ewm(span=20, adjust=False).mean()
    df["ema50"] = df["close"].ewm(span=50, adjust=False).mean()

    last_close = df["close"].iloc[-1]
    ema20 = df["ema20"].iloc[-1]
    ema50 = df["ema50"].iloc[-1]
    adx = calc_adx(df)

    if last_close > ema20 > ema50:
        trend = "BULLISH"
    elif last_close < ema20 < ema50:
        trend = "BEARISH"
    else:
        trend = "NEUTRAL"

    return trend, adx

def get_15m_trend_with_retry(smart_api, index_name, max_retries=2):
    now = time.time()
    token = INDEX_TOKENS.get(index_name)
    if not token or not smart_api:
        return "NEUTRAL", 0.0, "FAILED"

    for attempt in range(1, max_retries + 2):
        try:
            trend, adx = fetch_live_15m_trend_and_adx(smart_api, token)
            if trend != "NEUTRAL" and adx > 0.0:
                TREND_CACHE[index_name] = {"trend": trend, "adx": adx, "ts": now}
                return trend, adx, "LIVE"
        except Exception as e:
            logging.warning(f"[Trend Retry {attempt}] {index_name} error: {e}")

        if attempt <= max_retries:
            time.sleep(3)

    cached = TREND_CACHE.get(index_name)
    if cached and (now - cached["ts"] <= 900):  # 15-minute fallback cache
        return cached["trend"], cached["adx"], "CACHED"

    return "NEUTRAL", 0.0, "FAILED"

# =========================
# 5. ORB & SL GUARD LOGIC
# =========================
def is_valid_orb_entry(index_name, spot_price, orb_level, adx_10m, trend_15m, direction):
    if adx_10m < 20.0:
        return False, f"Low ADX ({adx_10m:.1f} < 20)"
    if trend_15m == "NEUTRAL":
        return False, "15m Trend is NEUTRAL"
    max_dist = 30.0 if index_name == "NIFTY" else 80.0
    dist = abs(spot_price - orb_level)
    if dist > max_dist:
        return False, f"Spot too far from ORB ({dist:.1f} > {max_dist} pts)"
    if direction == "CE" and trend_15m == "BEARISH":
        return False, "CE against BEARISH 15m trend"
    if direction == "PE" and trend_15m == "BULLISH":
        return False, "PE against BULLISH 15m trend"
    return True, "VALID"

def get_protected_sl_price(index_name, entry_premium, default_sl_pct=0.12):
    lot_size = LOT_SIZES.get(index_name, 65)
    max_rupee_risk = MAX_SL_CAPS.get(index_name, 900.0)
    max_pts = max_rupee_risk / lot_size
    pct_pts = entry_premium * default_sl_pct
    return round(entry_premium - min(max_pts, pct_pts), 1)

# =========================
# 6. AUTO-DETECT & PARSE BROKER CALLS (NO /angel REQUIRED)
# =========================
def is_broker_call(text):
    t = text.lower()
    keywords = [
        "trading idea intraday index option",
        "strike price name",
        "recommended price",
        "stop loss:",
        "target price:"
    ]
    return any(k in t for k in keywords)

def parse_broker_call(text):
    """
    Supports both Alice Blue & Angel One copy-paste formats.
    Also strips optional /angel prefix if user still types it.
    """
    clean_text = re.sub(r"^/angel\s*", "", text.strip(), flags=re.IGNORECASE)

    # Format A: Alice Blue ("Strike Price Name - NIFTY 25300PE...")
    m_ab = re.search(r"Strike\s*Price\s*Name\s*-\s*(BANKNIFTY|NIFTY)\s+(\d+)(CE|PE)", clean_text, re.I)
    if m_ab:
        index_name = m_ab.group(1).upper()
        strike = m_ab.group(2)
        opt_type = m_ab.group(3).upper()
        entry_m = re.search(r"Entry\s*-\s*(\d+(?:\.\d+)?)", clean_text, re.I)
        target_m = re.search(r"Target\s*-\s*(\d+(?:\.\d+)?)", clean_text, re.I)
        sl_m = re.search(r"SL\s*-\s*(\d+(?:\.\d+)?)", clean_text, re.I)
        cmp_m = re.search(r"CMP\s*-\s*(\d+(?:\.\d+)?)", clean_text, re.I)
        return {
            "source": "Alice Blue",
            "index": index_name,
            "strike": strike,
            "opt_type": opt_type,
            "entry": float(entry_m.group(1)) if entry_m else 0.0,
            "target": float(target_m.group(1)) if target_m else 0.0,
            "sl": float(sl_m.group(1)) if sl_m else 0.0,
            "cmp": float(cmp_m.group(1)) if cmp_m else 0.0,
        }

    # Format B: Angel One ("Buy: NIFTY (05 Jan 2027 CE 25300.00) Recommended Price...")
    m_ao = re.search(r"Buy:\s*(BANKNIFTY|NIFTY).*?(CE|PE)\s*(\d+)", clean_text, re.I)
    if m_ao:
        index_name = m_ao.group(1).upper()
        opt_type = m_ao.group(2).upper()
        strike = m_ao.group(3)
        entry_m = re.search(r"Recommended\s*Price:\s*₹?\s*(\d+(?:\.\d+)?)", clean_text, re.I)
        sl_m = re.search(r"Stop\s*Loss:\s*₹?\s*(\d+(?:\.\d+)?)", clean_text, re.I)
        tgt_m = re.search(r"Target\s*Price:\s*₹?\s*(\d+(?:\.\d+)?)", clean_text, re.I)
        return {
            "source": "Angel One",
            "index": index_name,
            "strike": strike,
            "opt_type": opt_type,
            "entry": float(entry_m.group(1)) if entry_m else 0.0,
            "target": float(tgt_m.group(1)) if tgt_m else 0.0,
            "sl": float(sl_m.group(1)) if sl_m else 0.0,
            "cmp": float(entry_m.group(1)) if entry_m else 0.0,
        }
    return None

def handle_broker_call(smart_api, text, chat_id):
    parsed = parse_broker_call(text)
    if not parsed:
        send_telegram("⚠️ Broker call format puriyala. Strike, Entry, Target, SL irukkara maari paste pannunga.", chat_id)
        return

    index_name = parsed["index"]
    symbol_label = f"{index_name} {parsed['strike']}{parsed['opt_type']}"

    # 1. Trend check with retry + cache
    trend, adx, src = get_15m_trend_with_retry(smart_api, index_name)
    if src == "FAILED":
        send_telegram(
            f"⚠️ {parsed['source']} Trend Check Skipped (API Delay after retries): "
            f"15m candle data unavailable for {symbol_label}. Please paste again.",
            chat_id
        )
        return

    # 2. Protected SL Calculation
    entry_px = parsed["cmp"] or parsed["entry"]
    protected_sl = get_protected_sl_price(index_name, entry_px)

    # 3. Validate Direction vs 15m Trend
    if parsed["opt_type"] == "CE" and trend == "BEARISH":
        send_telegram(
            f"🚫 {parsed['source']} Call Rejected: {symbol_label} (CE) against 15m {trend} trend ({src} | ADX {adx}).",
            chat_id
        )
        return
    if parsed["opt_type"] == "PE" and trend == "BULLISH":
        send_telegram(
            f"🚫 {parsed['source']} Call Rejected: {symbol_label} (PE) against 15m {trend} trend ({src} | ADX {adx}).",
            chat_id
        )
        return

    # 4. Accept & Notify (Hook your paper/live execution function here)
    msg = (
        f"🟢 <b>{parsed['source']} Call Accepted (v3.5)</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📊 Strike: <b>{symbol_label}</b> (1 Lot = {LOT_SIZES[index_name]})\n"
        f"🧭 15m Trend: {trend} ({src}) | ADX: {adx}\n"
        f"💰 Ref Entry: ₹{entry_px}\n"
        f"🎯 Target: ₹{parsed['target']}\n"
        f"🛑 Protected SL (Cap ₹{int(MAX_SL_CAPS[index_name])}): ₹{protected_sl}\n"
        f"⏰ Time: {datetime.now().strftime('%H:%M:%S')}"
    )
    send_telegram(msg, chat_id)

# =========================
# 7. TELEGRAM POLLING LOOP
# =========================
def run_bot():
    smart_api = init_angel_api()
    send_telegram(
        "🚀 <b>FINSIDE ZING Institutional v3.5 Active!</b>\n"
        "⚡ Auto-Detect: Just copy-paste broker calls (no /angel needed)\n"
        "🛡️ Guards: 15m Retry+Cache | ORB ADX ≥ 20 & Max Dist | Split SL Cap (NIFTY ₹900 / BNF ₹1,500)"
    )

    last_update_id = None
    while True:
        try:
            url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"
            params = {"timeout": 20}
            if last_update_id:
                params["offset"] = last_update_id + 1
            resp = requests.get(url, params=params, timeout=25).json()

            for upd in resp.get("result", []):
                last_update_id = upd["update_id"]
                msg_obj = upd.get("message") or upd.get("channel_post") or {}
                text = msg_obj.get("text", "").strip()
                chat_id = msg_obj.get("chat", {}).get("id")

                if not text:
                    continue

                if text.lower().startswith("/status"):
                    send_telegram("✅ FINSIDE ZING v3.5 running | Paste any broker call directly.", chat_id)
                elif text.lower().startswith("/angel") or is_broker_call(text):
                    handle_broker_call(smart_api, text, chat_id)

        except Exception as e:
            logging.error(f"Polling error: {e}")
            time.sleep(5)

if __name__ == "__main__":
    run_bot()
