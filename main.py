"""five_dollar_guard_bot: إشارات EUR/USD (ZigZag + MACD) مع حماية من الخسارة."""
import html
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import telebot
import yfinance as yf
from flask import Flask
from telebot.types import InlineKeyboardButton as Btn, InlineKeyboardMarkup

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

TOKEN = os.environ["TELEGRAM_TOKEN"]
CHAT_ID = str(os.environ["CHAT_ID"]).strip()
PORT = int(os.environ.get("PORT", 10000))
PAYOUT = float(os.environ.get("PAYOUT", 0.80))   # نسبة الربح: 0.80 = 80%
PIP_DEV = 0.0003                                 # انعكاس ZigZag: 3 pips
TZ = ZoneInfo("Africa/Algiers")

bot = telebot.TeleBot(TOKEN, parse_mode="HTML")
app = Flask(__name__)
lock = threading.RLock()

# كلش في الذاكرة: يتمسح كي السيرفر يعاود يشعل
S = {
    "po_id": None, "balance": 0.0, "stake": 1.0, "limit": 5.0,
    "day": None, "day_pnl": 0.0,
    "guard_pnl": 0.0, "blocked": False,
    "trades": 0, "wins": 0, "losses": 0,
    "pending": None, "next_id": 1,
    "awaiting": None,  # po_id / balance / stake / limit
}


def new_day_check():
    today = datetime.now(TZ).date()
    if S["day"] != today:
        S["day"], S["day_pnl"] = today, 0.0
        # الإيقاف يبقى حتى تضغط "ابدا من جديد"
        if not S["blocked"]:
            S["guard_pnl"] = 0.0


# ---------- الأزرار ----------
def kb(*rows):
    m = InlineKeyboardMarkup()
    for row in rows:
        m.row(*[Btn(text, callback_data=data) for text, data in row])
    return m


def main_menu():
    return kb(
        [("📊 إشارة جديدة", "signal"), ("💰 رصيدي", "balance")],
        [("⚙️ الإعدادات", "settings"), ("📈 إحصائياتي", "stats")],
        [("🔗 ربط Pocket Option ID", "link")],
    )


def back_menu():
    return kb([("🏠 القائمة", "menu")])


def result_menu(sid):
    return kb(
        [("✅ ربحت", f"win:{sid}"), ("❌ خسرت", f"loss:{sid}")],
        [("⏭️ ما دخلتش", f"skip:{sid}")],
    )


def blocked_menu():
    return kb([("🔄 ابدا من جديد", "restart")], [("🏠 القائمة", "menu")])


def send(text, markup=None):
    bot.send_message(CHAT_ID, text, reply_markup=markup or back_menu())


# ---------- التحليل ----------
def zigzag(prices, dev):
    """يرجع (الاتجاه: 1 طالع / -1 هابط / 0، مكان آخر قمة أو قاع مؤكد)."""
    trend, hi, lo, pivot = 0, 0, 0, 0
    for i, x in enumerate(prices):
        if trend >= 0 and x > prices[hi]:
            hi = i
        if trend <= 0 and x < prices[lo]:
            lo = i
        if trend == 0:
            if x - prices[lo] >= dev:
                trend, pivot, hi = 1, lo, i
            elif prices[hi] - x >= dev:
                trend, pivot, lo = -1, hi, i
        elif trend == 1 and prices[hi] - x >= dev:
            trend, pivot, lo = -1, hi, i
        elif trend == -1 and x - prices[lo] >= dev:
            trend, pivot, hi = 1, lo, i
    return trend, pivot


def analyze():
    """يرجع (UP/DOWN/None، السعر، السبب)."""
    df = yf.Ticker("EURUSD=X").history(period="5d", interval="1m")
    if df.empty:
        return None, None, "ما وصلتش البيانات من yfinance"
    now = datetime.now(timezone.utc)
    index = df.index.tz_convert("UTC")
    df = df[index + timedelta(minutes=1) <= now].dropna(subset=["Close"])  # شموع مسكرة برك
    if len(df) < 100:
        return None, None, "البيانات قليلة"

    close = df["Close"].tail(300)
    price = float(close.iloc[-1])
    age_sec = (now - close.index[-1].to_pydatetime()).total_seconds() - 60
    if age_sec > 180:
        return None, price, "البيانات قديمة (السوق مسكر ولا yfinance متأخر)"

    macd = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    hist = macd - macd.ewm(span=9, adjust=False).mean()
    h, prev = float(hist.iloc[-1]), float(hist.iloc[-2])
    trend, pivot = zigzag(close.tolist(), PIP_DEV)
    since = len(close) - 1 - pivot

    if trend == 1 and h > 0 and h > prev and since <= 8:
        return "UP", price, f"ZigZag دار قاع قبل {since} شموع، و MACD فوق خط الإشارة والزخم يزيد"
    if trend == -1 and h < 0 and h < prev and since <= 8:
        return "DOWN", price, f"ZigZag دار قمة قبل {since} شموع، و MACD تحت خط الإشارة والزخم يزيد"
    return None, price, "ZigZag و MACD ما راهمش متافقين ولا الحركة فاتت"


def do_signal():
    with lock:
        new_day_check()
        if S["blocked"]:
            return send(f"🛑 وصلت لحد الخسارة ({S['limit']:.2f}$). ريح شوية.", blocked_menu())
        if S["pending"]:
            p = S["pending"]
            return send("⚠️ سجل نتيجة الإشارة اللي فاتت قبل.", result_menu(p["id"]))
    send("⏳ راني نحلل...", InlineKeyboardMarkup())
    try:
        direction, price, reason = analyze()
    except Exception:
        logging.exception("analysis failed")
        return send("⚠️ صرا مشكل في جلب البيانات، عاود بعد شوية.")
    price_txt = f"\nالسعر: <code>{price:.5f}</code>" if price else ""
    if not direction:
        return send(f"😐 ما كانش إشارة قوية{price_txt}\nالسبب: {reason}",
                    kb([("📊 عاود حلل", "signal"), ("🏠 القائمة", "menu")]))
    with lock:
        if S["pending"] or S["blocked"]:
            return
        sid = S["next_id"]
        S["next_id"] += 1
        S["pending"] = {"id": sid, "stake": S["stake"]}
        stake = S["stake"]
    arrow = "🟢 UP ⬆️" if direction == "UP" else "🔴 DOWN ⬇️"
    send(f"<b>EUR/USD: {arrow}</b>{price_txt}\nالسبب: {reason}\nالمبلغ: {stake:.2f}$\n\n"
         "⚠️ ماشي مضمونة. سجل النتيجة من بعد:", result_menu(sid))


def record(action, sid):
    with lock:
        new_day_check()
        p = S["pending"]
        if not p or p["id"] != sid:
            return send("هاذي الإشارة تسجلت من قبل.")
        S["pending"] = None
        if action == "skip":
            return send("تمام، ما تحسبتش.", main_menu())
        won = action == "win"
        pnl = p["stake"] * PAYOUT if won else -p["stake"]
        S["trades"] += 1
        S["wins" if won else "losses"] += 1
        S["day_pnl"] += pnl
        S["guard_pnl"] += pnl
        S["balance"] += pnl
        if round(S["guard_pnl"], 2) <= -S["limit"]:
            S["blocked"] = True
            return send(f"🛑 وصلت لحد الخسارة ({S['limit']:.2f}$). حبست الإشارات.", blocked_menu())
        send(f"تسجلت: <b>{pnl:+.2f}$</b>\nاليوم: {S['day_pnl']:+.2f}$", main_menu())


def show_balance():
    with lock:
        new_day_check()
        po = html.escape(S["po_id"]) if S["po_id"] else "ما تربطش"
        send(f"💰 <b>رصيدي</b>\nPocket Option ID: <code>{po}</code>\n"
             f"الرصيد التجريبي: {S['balance']:.2f}$\nربح/خسارة اليوم: {S['day_pnl']:+.2f}$\n"
             "المستوى: Meta Lite",
             kb([("✏️ دخل الرصيد التجريبي", "set:balance")], [("🏠 القائمة", "menu")]))


def show_settings():
    send(f"⚙️ <b>الإعدادات</b>\nمبلغ الصفقة: {S['stake']:.2f}$\nحد الخسارة: {S['limit']:.2f}$",
         kb([("💵 مبلغ الصفقة", "set:stake"), ("🛑 حد الخسارة", "set:limit")],
            [("🏠 القائمة", "menu")]))


def ask(field):
    prompts = {
        "po_id": "ابعث Pocket Option ID تاعك (أرقام برك، ما تبعثش كلمة السر):",
        "balance": "ابعث الرصيد التجريبي، مثلا 50",
        "stake": "ابعث مبلغ الصفقة، مثلا 1",
        "limit": "ابعث حد الخسارة، مثلا 5",
    }
    S["awaiting"] = field
    send(prompts[field])


# ---------- Telegram ----------
def allowed(chat_id):
    return str(chat_id) == CHAT_ID


@bot.message_handler(commands=["start", "menu"])
def start(msg):
    if not allowed(msg.chat.id):
        return
    S["awaiting"] = None
    send("🤖 <b>five_dollar_guard_bot</b>\nEUR/USD • 1 دقيقة • ZigZag + MACD\nاختار:", main_menu())


@bot.message_handler(func=lambda m: True)
def text_input(msg):
    if not allowed(msg.chat.id):
        return
    with lock:
        field = S["awaiting"]
        value = (msg.text or "").strip()
        if not field:
            return send("اختار من القائمة:", main_menu())
        if field == "po_id":
            if not (value.isascii() and value.isdigit() and 4 <= len(value) <= 20):
                return send("❌ الـ ID لازم أرقام برك، عاود.")
            S["po_id"] = value
        else:
            try:
                number = round(float(value.replace(",", ".").replace("$", "")), 2)
            except ValueError:
                return send("❌ ابعث رقم صحيح.")
            minimum = 0 if field == "balance" else 0.01
            if not minimum <= number <= 1_000_000:
                return send("❌ الرقم خارج المجال.")
            S[field] = number
            if field == "limit" and S["guard_pnl"] <= -number:
                S["blocked"] = True
        S["awaiting"] = None
        send("✅ تحفظ.", main_menu())


@bot.callback_query_handler(func=lambda c: True)
def on_button(call):
    bot.answer_callback_query(call.id)
    if not allowed(call.message.chat.id):
        return
    data = call.data
    S["awaiting"] = None
    if data == "menu":
        send("القائمة:", main_menu())
    elif data == "signal":
        do_signal()
    elif data == "balance":
        show_balance()
    elif data == "settings":
        show_settings()
    elif data == "stats":
        rate = 100 * S["wins"] / S["trades"] if S["trades"] else 0
        send(f"📈 <b>إحصائياتي</b>\nالصفقات: {S['trades']}\nربحت: {S['wins']}\n"
             f"خسرت: {S['losses']}\nنسبة الربح: {rate:.0f}%")
    elif data == "link":
        ask("po_id")
    elif data.startswith("set:"):
        ask(data.split(":", 1)[1])
    elif data == "restart":
        with lock:
            S["blocked"], S["guard_pnl"], S["pending"] = False, 0.0, None
        send("🔄 بدينا من جديد. خليك حذر.", main_menu())
    elif data.split(":")[0] in ("win", "loss", "skip"):
        action, sid = data.split(":")
        record(action, int(sid))


@app.route("/")
def home():
    return "five_dollar_guard_bot is running"


if __name__ == "__main__":
    threading.Thread(
        target=lambda: app.run(host="0.0.0.0", port=PORT, use_reloader=False),
        daemon=True,
    ).start()
    bot.remove_webhook()
    bot.infinity_polling(timeout=30, long_polling_timeout=30)
