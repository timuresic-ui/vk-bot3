import os
import json
import time
import threading
import requests
import vk_api
import vk_api.utils
import re
from datetime import datetime, timedelta

TOKEN = os.getenv("VK_TOKEN", "")           # токен из переменных окружения
GROUP_ID = int(os.getenv("VK_GROUP_ID", "0"))  # id группы бота — теперь обязателен!

PHRASE = r"\bваш\s+клан\b"
EXACT_PHRASE = r"^\s*про\s*$"               # команда "про" — только точное совпадение
TIMER_PHRASE = r"^\s*таймер\s*$"            # команда "таймер" — только точное совпадение
LOG_PHRASE = r"^\s*лог\s*$"                 # команда "лог" — только точное совпадение
CHANGE_TIME_PHRASE = r"^\s*изменить\s+время\s+(\d+)\s*$"   # "изменить время 300"
PING_TEXT = "пуньк"
REPLY_TEXT = "Клан найден! Ответ через {m} мин. {s} сек."
WARNING_SECONDS = 10                # за сколько секунд до конца таймера предупреждаем
WARNING_TEXT = "Клан атака"
NO_TIMER_TEXT = "Таймер не запущен"
IDLE_TIMEOUT = 600                  # 10 минут тишины = 600 секунд
IDLE_TEXT = "Где атаки? Я уже красный"
HIST_COUNT = 20                     # сколько последних сообщений смотрим при поиске заказчика
MIN_SECONDS = 10                    # нижняя граница таймера
MAX_SECONDS = 86400                 # верхняя граница: сутки
DEFAULT_TIMEOUT = 410               # значение по умолчанию: 6 минут 50 секунд

GORILLA_MARK = "@gorillabot"        # признак того, что Gorilla отвечает на команду атаки
ATTACK_WORD = "атака"               # что ищем в командах пользователей, когда ищем заказчика

trigger = re.compile(PHRASE, re.IGNORECASE)
exact_trigger = re.compile(EXACT_PHRASE, re.IGNORECASE)
timer_trigger = re.compile(TIMER_PHRASE, re.IGNORECASE)
log_trigger = re.compile(LOG_PHRASE, re.IGNORECASE)
change_time_trigger = re.compile(CHANGE_TIME_PHRASE, re.IGNORECASE)

# --- Кнопка "Лог" ---
LOG_KEYBOARD = json.dumps({
    "inline": True,
    "buttons": [[{
        "action": {
            "type": "callback",
            "label": "Лог",
            "payload": json.dumps({"action": "show_log"}),
        },
        "color": "secondary",
    }]]
})

# --- Хранение таймера между перезапусками ---
DATA_DIR = os.getenv("DATA_DIR", "/app/data")
SETTINGS_FILE = os.path.join(DATA_DIR, "timer_settings.json")

def load_timeout():
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            value = int(json.load(f).get("timeout_seconds", DEFAULT_TIMEOUT))
            if MIN_SECONDS <= value <= MAX_SECONDS:
                return value
    except (FileNotFoundError, ValueError, OSError, json.JSONDecodeError):
        pass
    return DEFAULT_TIMEOUT

def save_timeout(value):
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump({"timeout_seconds": value}, f)
        return True
    except OSError as e:
        print(f"Не удалось сохранить настройку таймера: {e}")
        return False

TIMEOUT_SECONDS = load_timeout()    # 6 минут 50 секунд, пока не изменят командой

vk_session = vk_api.VkApi(token=TOKEN)
vk = vk_session.get_api()

# каждый таймер: [peer_id, mention_id, send_time, предупреждение отправлено?]
pending_replies = []
last_trigger = None                 # (время последней команды, чат команды)

# (peer_id, msg_id) — сообщения, на которые уже сработали, чтобы не дублировать
triggered = set()
# id нажатий кнопок — защита от повторной доставки события
event_seen = set()

def send_message(peer_id, text, keyboard=None):
    params = {
        "peer_id": peer_id,
        "message": text,
        "random_id": vk_api.utils.get_random_id(),
    }
    if keyboard:
        params["keyboard"] = keyboard
    vk.method("messages.send", params)

def fire(peer_id, mention_id):
    """Отправляем 'пуньк' с кнопкой и ставим таймер."""
    global last_trigger
    try:
        send_message(peer_id, PING_TEXT, keyboard=LOG_KEYBOARD)
        print(f"Отправил '{PING_TEXT}' (с кнопкой 'Лог') в чат {peer_id}")
    except vk_api.exceptions.VkApiError as e:
        print(f"Не удалось отправить '{PING_TEXT}' в {peer_id}: {e}")
    send_time = datetime.now() + timedelta(seconds=TIMEOUT_SECONDS)
    pending_replies.append([peer_id, mention_id, send_time, False])
    last_trigger = (datetime.now(), peer_id)
    print(f"Триггер найден в чате {peer_id}. Упомяну id{mention_id}. Ответ отправлю в {send_time.strftime('%H:%M:%S')} ({TIMEOUT_SECONDS} сек.)")

def format_remaining(seconds_left):
    m, s = divmod(max(0, int(seconds_left)), 60)
    return f"{m} мин. {s} сек."

def find_commander(ordered, trigger_index, fallback_id):
    """Ищем автора команды атаки: идём назад по истории, пропуская сообщения ботов и сообществ."""
    earlier = ordered[:trigger_index]
    # 1. Последнее сообщение от человека со словом «атака»
    for msg in reversed(earlier):
        from_id = msg.get("from_id")
        if from_id is None or from_id < 0:
            continue          # сообщения сообществ (ботов, включая нас и Gorilla) пропускаем
        if ATTACK_WORD in msg.get("text", "").lower():
            return from_id
    # 2. Запасной вариант — последнее сообщение от человека без всяких условий
    for msg in reversed(earlier):
        from_id = msg.get("from_id")
        if from_id is not None and from_id > 0:
            return from_id
    # 3. Совсем ничего не нашли — упоминаем автора триггера
    return fallback_id

def get_mention(msg):
    """Определяем, кого упоминать в ответе."""
    text = msg.get("text", "")
    from_id = msg.get("from_id")
    peer_id = msg.get("peer_id")
    if exact_trigger.match(text):
        # «про»: упоминаем самого автора команды
        return from_id
    try:
        hist = vk.method("messages.getHistory", {"peer_id": peer_id, "count": HIST_COUNT})
    except vk_api.exceptions.VkApiError as e:
        print(f"Не удалось получить историю {peer_id}: {e}")
        return from_id
    items = hist.get("items", [])
    ordered = list(reversed(items))   # от старых к новым
    # находим позицию триггерного сообщения в истории
    idx = next((i for i, m in enumerate(ordered) if m.get("id") == msg.get("id")),
               len(ordered) - 1)
    if GORILLA_MARK in text.lower():
        # Gorilla отвечает на команду атаки — ищем, кто команду подал
        reply = msg.get("reply_message") or {}
        rid = reply.get("from_id")
        if rid is not None and rid > 0:
            print(f"У Gorilla есть reply — заказчик id{rid}")
            return rid
        mention_id = find_commander(ordered, idx, from_id)
        print(f"Заказчик найден по истории: id{mention_id}")
        return mention_id
    # обычный случай: автор предыдущего сообщения
    if idx > 0:
        prev_from_id = ordered[idx - 1].get("from_id")
        if prev_from_id is not None:
            return prev_from_id
    print(f"Предыдущее сообщение не найдено — упоминаю автора триггера id{from_id}")
    return from_id

def handle_message(msg):
    """Обработка входящего сообщения (нового или отредактированного)."""
    peer_id = msg.get("peer_id")
    if peer_id is None:
        return
    mid = msg.get("id")
    from_id = msg.get("from_id")
    if from_id is None or mid is None:
        return
    # свои собственные сообщения пропускаем, чтобы не зациклиться на «пуньке»
    if from_id == -GROUP_ID:
        return
    text = msg.get("text", "")
    if (peer_id, mid) in triggered:
        return
    if trigger.search(text) or exact_trigger.match(text):
        triggered.add((peer_id, mid))
        mention_id = get_mention(msg)
        fire(peer_id, mention_id)
    elif timer_trigger.match(text) or log_trigger.match(text):
        triggered.add((peer_id, mid))
        answer_timer(peer_id)
    else:
        m = change_time_trigger.match(text)
        if m:
            triggered.add((peer_id, mid))
            change_time(peer_id, int(m.group(1)))

def handle_button(event):
    """Обработка нажатия кнопки на сообщении."""
    obj = event.get("object", {})
    peer_id = obj.get("peer_id")
    event_id = obj.get("event_id")
    payload = obj.get("payload", {})
    if peer_id is None or event_id is None:
        return
    if event_id in event_seen:
        return
    event_seen.add(event_id)
    if len(event_seen) > 2000:
        event_seen.clear()
    if payload.get("action") == "show_log":
        answer_timer(peer_id)

def answer_timer(peer_id):
    """Отвечаем, сколько осталось до ближайшего таймера в этом чате."""
    now = datetime.now()
    chat_timers = [t for t in pending_replies if t[0] == peer_id]
    if not chat_timers:
        try:
            send_message(peer_id, NO_TIMER_TEXT)
            print(f"В {peer_id} нет активных таймеров — ответил об этом")
        except vk_api.exceptions.VkApiError as e:
            print(f"Не удалось отправить ответ на 'лог' в {peer_id}: {e}")
        return
    nearest = min(chat_timers, key=lambda t: t[2])
    left = (nearest[2] - now).total_seconds()
    text = f"До ответа осталось {format_remaining(left)}"
    try:
        send_message(peer_id, text)
        print(f"Ответил на 'лог' в {peer_id}: осталось {format_remaining(left)}")
    except vk_api.exceptions.VkApiError as e:
        print(f"Не удалось отправить ответ на 'лог' в {peer_id}: {e}")

def change_time(peer_id, seconds):
    """Меняем основной таймер и сохраняем настройку на диск."""
    global TIMEOUT_SECONDS
    if not (MIN_SECONDS <= seconds <= MAX_SECONDS):
        try:
            send_message(peer_id, f"Время должно быть от {MIN_SECONDS} до {MAX_SECONDS} секунд")
        except vk_api.exceptions.VkApiError as e:
            print(f"Не удалось отправить отказ в {peer_id}: {e}")
        print(f"Отклонено значение {seconds} сек.")
        return
    TIMEOUT_SECONDS = seconds
    saved = save_timeout(seconds)
    if saved:
        text = f"Таймер изменён: теперь ответ придёт через {format_remaining(seconds)}"
    else:
        text = f"Таймер изменён на {format_remaining(seconds)}, но сохранить настройку не удалось — после перезапуска вернётся прежняя"
    try:
        send_message(peer_id, text)
        print(f"Таймер изменён на {seconds} сек. (сохранение: {'да' if saved else 'нет'})")
    except vk_api.exceptions.VkApiError as e:
        print(f"Не удалось отправить подтверждение в {peer_id}: {e}")

def check_warning():
    """За 10 секунд до конца таймера отправляем предупреждение."""
    now = datetime.now()
    for t in pending_replies:
        peer_id, mention_id, send_time, warned = t
        if not warned and now >= send_time - timedelta(seconds=WARNING_SECONDS):
            try:
                send_message(peer_id, WARNING_TEXT)
                print(f"Отправил предупреждение '{WARNING_TEXT}' в чат {peer_id}")
            except vk_api.exceptions.VkApiError as e:
                print(f"Не удалось отправить предупреждение в {peer_id}: {e}")
            t[3] = True

def check_pending():
    now = datetime.now()
    for t in list(pending_replies):
        peer_id, mention_id, send_time, warned = t
        if now >= send_time:
            try:
                send_message(
                    peer_id,
                    f"[id{mention_id}|Привет!] {REPLY_TEXT.format(m=TIMEOUT_SECONDS // 60, s=TIMEOUT_SECONDS % 60)}",
                )
            except vk_api.exceptions.VkApiError as e:
                print(f"Не удалось отправить в {peer_id}: {e}")
            pending_replies.remove(t)
            print("Ответ отправлен.")

def check_idle():
    """Если 10 минут после последней команды нет новой — напоминаем."""
    global last_trigger
    if last_trigger is None:
        return
    last_time, peer_id = last_trigger
    if datetime.now() - last_time >= timedelta(seconds=IDLE_TIMEOUT):
        try:
            send_message(peer_id, IDLE_TEXT)
            print(f"Отправил напоминание в чат {peer_id} после {IDLE_TIMEOUT // 60} минут тишины")
        except vk_api.exceptions.VkApiError as e:
            print(f"Не удалось отправить напоминание в {peer_id}: {e}")
        last_trigger = None

# --- Long Poll ---
class LongPoll:
    """Ручная обёртка над groups.getLongPollServer: ловим и сообщения, и нажатия кнопок."""
    LP_MODE = 2 + 2048   # 2 — все сообщения, 2048 — события message_event (нажатия кнопок)
    VERSION = 3

    def __init__(self, vk, group_id):
        self.vk = vk
        self.group_id = group_id
        self.server = None
        self.key = None
        self.ts = None
        self.wait = 25

    def get_server(self):
        data = self.vk.method("groups.getLongPollServer", {"group_id": self.group_id})
        self.server = data["server"]
        self.key = data["key"]
        self.ts = data["ts"]
        print("Long Poll сервер получен")

    def check(self):
        if self.server is None:
            self.get_server()
        try:
            resp = requests.get(
                self.server,
                params={
                    "act": "a_check",
                    "key": self.key,
                    "ts": self.ts,
                    "wait": self.wait,
                    "mode": self.LP_MODE,
                    "version": self.VERSION,
                },
                timeout=self.wait + 5,
            ).json()
        except (requests.RequestException, ValueError):
            time.sleep(3)
            self.server = None   # переподключимся со свежим сервером
            return []
        if resp.get("failed"):
            code = resp.get("failed")
            if code == 1:
                # истёк ts — просто продолжаем с новым
                self.ts = resp.get("ts", self.ts)
            else:
                # ключ или сервер устарели — получаем всё заново
                self.server = None
                time.sleep(1)
            return []
        self.ts = resp.get("ts", self.ts)
        return resp.get("updates", [])

    def run(self):
        while True:
            try:
                for update in self.check():
                    try:
                        handle_update(update)
                    except Exception as e:
                        print(f"Ошибка обработки события: {e}")
            except vk_api.exceptions.VkApiError as e:
                print(f"Ошибка VK API: {e}")
                self.server = None
                time.sleep(5)
            except Exception as e:
                print(f"Ошибка: {e}")
                self.server = None
                time.sleep(5)

def handle_update(update):
    utype = update.get("type")
    obj = update.get("object", {})
    if utype == "message_new":
        # в версии 3 сообщение лежит внутри ключа "message"
        msg = obj.get("message", obj)
        handle_message(msg)
    elif utype == "message_reply":
        # так приходят ОТРЕДАКТИРОВАННЫЕ сообщения — теперь ловим их сразу,
        # без скана истории и сравнения текстов
        handle_message(obj)
    elif utype == "message_event":
        handle_button(update)

def listen():
    poller = LongPoll(vk, GROUP_ID)
    t = threading.Thread(target=poller.run, daemon=True)
    t.start()
    while True:
        try:
            check_warning()
            check_pending()
            check_idle()
            time.sleep(2)
        except Exception as e:
            print(f"Ошибка в основном цикле: {e}")
            time.sleep(5)

if __name__ == "__main__":
    if not GROUP_ID:
        print("ОШИБКА: не задан VK_GROUP_ID — Long Poll без него не работает")
    elif not TOKEN:
        print("ОШИБКА: не задан VK_TOKEN")
    else:
        print(f"Бот запущен на Long Poll (группа {GROUP_ID}), жду команды 'ваш клан', 'про', 'таймер'/'лог' или 'изменить время N' (сейчас {TIMEOUT_SECONDS} сек.)...")
        listen()
