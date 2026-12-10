import os, time, threading, traceback, requests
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
lock = threading.RLock()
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
    data = r.json()
    if "error" in data:
        print("UPSTASH ERROR:", data["error"], flush=True)
    return data.get("result")

# ---------- Telegram ----------
def tg_send(chat_id, text):
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": chat_id, "text": text}, timeout=10)
        if r.status_code == 403:          # пользователь заблокировал бота
            redis("SREM", "subs", str(chat_id))
        elif r.status_code != 200:
            print("TG status", r.status_code, r.text, flush=True)
    except Exception as e:
        print("TG error:", e, flush=True)

def broadcast(text):
    try:
        subs = redis("SMEMBERS", "subs") or []
    except Exception as e:
        print("Redis error:", e, flush=True)
        subs = []
    print(f"BROADCAST to {len(subs)} subs: {text[:40]}", flush=True)
    for cid in subs:
        tg_send(cid, text)

# ---------- Проверка таймаута (вызывается из потока и по запросам) ----------
def check_timeout():
    global power_on, off_since
    with lock:
        if power_on and time.time() - last_seen > TIMEOUT:
            power_on = False
            off_since = last_seen
            print("TIMEOUT: света нет", flush=True)
            broadcast("🔌 Света нет! (или пропал интернет, уточню, когда сигнал вернётся)")

def status_text():
    check_timeout()
    if power_on:
        return "есть"
    if power_on is False:
        return "нет"
    return "неизвестно"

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
        tg_send(chat_id, f"✅ Вы подписаны на уведомления о свете.\nСейчас свет: {status_text()}.\n/status — проверить свет\n/stop — отписаться.")
    elif text.startswith("/status"):
        tg_send(chat_id, f"Сейчас свет: {status_text()}.")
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
        check_timeout()    # если пауза была долгой, сначала фиксируем отключение
        now = time.time()
        if power_on is False:
            off_sec = now - off_since
            if up is not None and up + 5 >= off_sec:
                broadcast(
                    f"⚠️ Свет был, пропадал интернет на {fmt_dur(off_sec)} "
                    f"(с {fmt_time(off_since)} до {fmt_time(now)}).\n"
                    f"Сообщение «Света нет» было ложной тревогой.")
            elif up is not None:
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

# Диагностика: откройте в браузере /status?key=ВАШ_SECRET
@app.route("/status")
def status():
    if request.args.get("key") != SECRET:
        return "forbidden", 403
    st = status_text()
    ago = int(time.time() - last_seen) if last_seen else -1
    return (f"power: {st}\nlast ping: {ago} sec ago\n"
            f"watchdog alive: {wd_thread.is_alive()}", 200,
            {"Content-Type": "text/plain; charset=utf-8"})

# ---------- Фоновая проверка ----------
def watchdog():
    last_keepalive = 0
    last_beat = 0
    while True:
        try:
            time.sleep(5)
            check_timeout()
            if time.time() - last_beat > 300:
                last_beat = time.time()
                print("watchdog alive, power_on =", power_on, flush=True)
            # раз в сутки трогаем Redis, чтобы база не считалась неактивной
            if time.time() - last_keepalive > 86400:
                redis("PING")
                last_keepalive = time.time()
        except Exception:
            print("WATCHDOG ERROR:", traceback.format_exc(), flush=True)
            time.sleep(5)

wd_thread = threading.Thread(target=watchdog, daemon=True)
wd_thread.start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
