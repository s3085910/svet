import os, json, time, threading, traceback, requests
from datetime import datetime
from zoneinfo import ZoneInfo
from flask import Flask, request

BOT_TOKEN     = os.environ["BOT_TOKEN"]
SECRET        = os.environ["SECRET"]
UPSTASH_URL   = os.environ["UPSTASH_URL"].rstrip("/")
UPSTASH_TOKEN = os.environ["UPSTASH_TOKEN"]
TIMEOUT = 60            # секунд без пинга = света нет
SAVE_EVERY = 60         # как часто сохранять last_seen в Upstash
TZ = ZoneInfo("Europe/Kyiv")

app = Flask(__name__)
lock = threading.RLock()
state = {"power_on": None, "last_seen": 0.0, "off_since": None}
last_saved = 0.0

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

# ---------- Upstash Redis ----------
def redis(*cmd):
    """Возвращает result или None при ошибке (ошибка пишется в Logs)."""
    try:
        r = requests.post(UPSTASH_URL,
            headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
            json=list(cmd), timeout=10)
        data = r.json()
        if "error" in data:
            print("UPSTASH ERROR:", data["error"], flush=True)
            return None
        return data.get("result")
    except Exception as e:
        print("UPSTASH EXCEPTION:", e, flush=True)
        return None

def save_state():
    global last_saved
    redis("SET", "state", json.dumps(state))
    last_saved = time.time()

def load_state():
    raw = redis("GET", "state")
    if raw:
        try:
            state.update(json.loads(raw))
            print("STATE LOADED:", state, flush=True)
        except Exception as e:
            print("STATE PARSE ERROR:", e, flush=True)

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
    subs = redis("SMEMBERS", "subs") or []
    print(f"BROADCAST to {len(subs)} subs: {text[:50]!r}", flush=True)
    for cid in subs:
        tg_send(cid, text)

# ---------- Логика света ----------
def _check_timeout_locked():
    """Вызывать под lock. Возвращает текст сообщения или None."""
    if state["power_on"] and time.time() - state["last_seen"] > TIMEOUT:
        state["power_on"] = False
        state["off_since"] = state["last_seen"]
        save_state()
        print("TIMEOUT: света нет", flush=True)
        return "🔌 Света нет! (или пропал интернет, уточню, когда сигнал вернётся)"
    return None

def check_timeout():
    with lock:
        msg = _check_timeout_locked()
    if msg:
        broadcast(msg)

def status_text():
    check_timeout()
    p = state["power_on"]
    return "есть" if p else ("нет" if p is False else "неизвестно")

# ---------- Telegram webhook ----------
@app.route(f"/tg/{SECRET}", methods=["POST"])
def tg_webhook():
    msg = (request.get_json(silent=True) or {}).get("message")
    if not msg:
        return "ok"
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()

    if text.startswith("/start"):
        res = redis("SADD", "subs", str(chat_id))
        if res is None:
            tg_send(chat_id, "⚠️ Не удалось сохранить подписку (ошибка базы). Попробуйте позже.")
        else:
            tg_send(chat_id, f"✅ Вы подписаны на уведомления о свете.\n"
                             f"Сейчас свет: {status_text()}.\n/stop — отписаться.")
    elif text.startswith("/status"):
        tg_send(chat_id, f"Сейчас свет: {status_text()}.")
    elif text.startswith("/stop"):
        redis("SREM", "subs", str(chat_id))
        tg_send(chat_id, "Вы отписались. Чтобы вернуться, нажмите /start.")
    return "ok"

# ---------- Пинги от ESP ----------
@app.route("/ping")
def ping():
    if request.args.get("key") != SECRET:
        return "forbidden", 403
    up = request.args.get("up", type=int)   # секунд с включения ESP
    msgs = []
    with lock:
        now = time.time()
        m = _check_timeout_locked()
        if m:
            msgs.append(m)
        was_off = state["power_on"] is False
        if was_off:
            off_since = state["off_since"]
            off_sec = now - off_since
            if up is not None and up + 5 >= off_sec:
                msgs.append(
                    f"⚠️ Свет был, пропадал интернет на {fmt_dur(off_sec)} "
                    f"(с {fmt_time(off_since)} до {fmt_time(now)}).\n"
                    f"Сообщение «Света нет» было ложной тревогой.")
            elif up is not None:
                power_back = now - up
                dark_sec = max(power_back - off_since, 0)
                t = (f"💡 Свет есть!\n"
                     f"Свет пропал в {fmt_time(off_since)}, дали в {fmt_time(power_back)} "
                     f"(не было {fmt_dur(dark_sec)}).")
                if up >= 60:
                    t += (f"\nИнтернет появился в {fmt_time(now)} "
                          f"(через {fmt_dur(up)} после света).")
                msgs.append(t)
            else:
                msgs.append(
                    f"💡 Свет есть! Не было {fmt_dur(off_sec)} "
                    f"(с {fmt_time(off_since)} до {fmt_time(now)}).")
        changed = state["power_on"] is not True
        state["last_seen"] = now
        state["power_on"] = True
        if changed or now - last_saved > SAVE_EVERY:
            save_state()
    for m in msgs:
        broadcast(m)
    return "ok"

# ---------- Служебные адреса ----------
@app.route("/health")
def health():
    check_timeout()          # UptimeRobot тоже проверяет отключение
    return "ok"

@app.route("/check")
def check():
    if request.args.get("key") != SECRET:
        return "forbidden", 403
    check_timeout()
    return "ok"

@app.route("/status")
def status():
    if request.args.get("key") != SECRET:
        return "forbidden", 403
    st = status_text()
    ago = int(time.time() - state["last_seen"]) if state["last_seen"] else -1
    return (f"power: {st}\nlast ping: {ago} sec ago\n"
            f"watchdog alive: {wd_thread.is_alive()}", 200,
            {"Content-Type": "text/plain; charset=utf-8"})

# ---------- Фоновая проверка ----------
def watchdog():
    last_beat = 0
    while True:
        try:
            time.sleep(5)
            check_timeout()
            if time.time() - last_beat > 300:
                last_beat = time.time()
                print("watchdog alive, power_on =", state["power_on"], flush=True)
        except Exception:
            print("WATCHDOG ERROR:", traceback.format_exc(), flush=True)
            time.sleep(5)

try:
    load_state()
except Exception:
    print("LOAD ERROR:", traceback.format_exc(), flush=True)

wd_thread = threading.Thread(target=watchdog, daemon=True)
wd_thread.start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
