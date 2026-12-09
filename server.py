import os, time, threading, requests
from datetime import datetime
from zoneinfo import ZoneInfo
from flask import Flask, request

BOT_TOKEN     = os.environ["BOT_TOKEN"]
SECRET        = os.environ["SECRET"]
UPSTASH_URL   = os.environ["UPSTASH_URL"]
UPSTASH_TOKEN = os.environ["UPSTASH_TOKEN"]
TIMEOUT = 60  # секунд без сигнала = проблема
TZ = ZoneInfo("Europe/Kyiv")

app = Flask(__name__)
lock = threading.Lock()
last_seen = 0
power_on = None      # None = ещё не знаем
off_since = None

# ---------- Вспомогательное ----------
def fmt_dur(sec):
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} ч {m} мин"
    if m:
        return f"{m} мин"
    return f"{s} сек"

def fmt_time(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%H:%M")

# ---------- Redis (Upstash REST) ----------
def redis(*cmd):
    r = requests.post(UPSTASH_URL,
        headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
        json=list(cmd), timeout=10)
    return r.json().get("result")

# ---------- Telegram ----------
def tg_send(chat_id, text):
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": chat_id, "text": text}, timeout=10)
        if r.status_code == 403:          # пользователь заблокировал бота
            redis("SREM", "subs", str(chat_id))
    except Exception as e:
        print("TG error:", e)

def broadcast(text):
    try:
        subs = redis("SMEMBERS", "subs") or []
    except Exception as e:
        print("Redis error:", e)
        subs = []
    for cid in subs:
        tg_send(cid, text)

# ---------- Приём сообщений от Telegram ----------
@app.route(f"/tg/{SECRET}", methods=["POST"])
def tg_webhook():
    msg = (request.get_json(silent=True) or {}).get("message")
    if not msg:
        return "ok"
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()

    if text.startswith("/start"):
        redis("SADD", "subs", str(chat_id))
        status = "есть" if power_on else ("нет" if power_on is False else "неизвестно")
        tg_send(chat_id, f"✅ Вы подписаны на уведомления о свете.\nСейчас свет: {status}.\n/stop — отписаться.")
    elif text.startswith("/stop"):
        redis("SREM", "subs", str(chat_id))
        tg_send(chat_id, "Вы отписались. Чтобы вернуться, нажмите /start.")
    return "ok"

# ---------- Пинги от ESP ----------
@app.route("/ping")
def ping():
    global last_seen, power_on, off_since
    if request.args.get("key") != SECRET:
        return "forbidden", 403
    up = request.args.get("up", type=int)   # сколько секунд ESP работает без перезагрузки
    with lock:
        now = time.time()
        if power_on is False:
            off_sec = now - off_since
            if up is not None and up + 5 >= off_sec:
                # ESP не перезагружалась: свет был, пропадал только интернет
                broadcast(
                    f"⚠️ Свет был, пропадал интернет на {fmt_dur(off_sec)} "
                    f"(с {fmt_time(off_since)} до {fmt_time(now)}).\n"
                    f"Сообщение «Света нет» было ложной тревогой.")
            elif up is not None:
                # ESP перезагрузилась: свет вернулся в момент (now - up)
                power_back = now - up
                dark_sec = max(power_back - off_since, 0)
                text = (f"💡 Свет есть!\n"
                        f"Свет пропал в {fmt_time(off_since)}, дали в {fmt_time(power_back)} "
                        f"(не было {fmt_dur(dark_sec)}).")
                if up >= 60:
                    text += (f"\nИнтернет появился в {fmt_time(now)} "
                             f"(через {fmt_dur(up)} после света).")
                broadcast(text)
            else:
                broadcast(
                    f"💡 Свет есть! Не было {fmt_dur(off_sec)} "
                    f"(с {fmt_time(off_since)} до {fmt_time(now)}).")
        last_seen = now
        power_on = True
    return "ok"

@app.route("/health")
def health():
    return "ok"

# ---------- Проверка: пропал ли сигнал ----------
def watchdog():
    global power_on, off_since
    last_keepalive = 0
    while True:
        time.sleep(5)
        with lock:
            if power_on and time.time() - last_seen > TIMEOUT:
                power_on = False
                off_since = last_seen
                broadcast("🔌 Света нет! (или пропал интернет, уточню, когда сигнал вернётся)")
        # раз в сутки трогаем Redis, чтобы база не считалась неактивной
        if time.time() - last_keepalive > 86400:
            try:
                redis("PING")
                last_keepalive = time.time()
            except Exception as e:
                print("Redis keepalive error:", e)

threading.Thread(target=watchdog, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
