"""Логика бота: разбор сообщений, таймеры, статистика. Сети здесь нет."""
import json
import re
import sqlite3
import threading
import time
import unicodedata
import zlib
from datetime import datetime, timedelta, timezone

MSK = timezone(timedelta(hours=3))
CHAT_BASE = 2_000_000_000
INTERVALS = (5, 7, 8, 9, 10)
LEAD = 5            # за сколько секунд до конца напоминать

SCHEMA = """
CREATE TABLE IF NOT EXISTS players(pid INTEGER PRIMARY KEY AUTOINCREMENT,
  vk_id INTEGER UNIQUE NOT NULL, name TEXT NOT NULL, dm_chat INTEGER);
CREATE TABLE IF NOT EXISTS chats(peer INTEGER PRIMARY KEY, title TEXT);
CREATE TABLE IF NOT EXISTS settings(peer INTEGER, user INTEGER,
  enabled INTEGER NOT NULL DEFAULT 0, minutes INTEGER NOT NULL DEFAULT 10,
  PRIMARY KEY(peer, user));
CREATE TABLE IF NOT EXISTS timers(peer INTEGER, user INTEGER, started INTEGER,
  due INTEGER, state TEXT, PRIMARY KEY(peer, user));
CREATE TABLE IF NOT EXISTS requests(peer INTEGER, cmid INTEGER, user INTEGER,
  ts INTEGER, state TEXT DEFAULT 'open', PRIMARY KEY(peer, cmid));
CREATE TABLE IF NOT EXISTS seen(peer INTEGER, key TEXT, PRIMARY KEY(peer, key));
CREATE TABLE IF NOT EXISTS attacks(peer INTEGER, user INTEGER, won INTEGER, ts INTEGER);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""


def normalize(text):
    text = "".join(c for c in unicodedata.normalize("NFKC", text or "")
                   if unicodedata.category(c) not in ("Cf", "Mn", "Me")
                   or c == "\u0306")
    text = unicodedata.normalize("NFC", text).lower().replace("ё", "е")
    return " ".join(re.findall(r"[a-zа-я0-9]+", text))


def parse_game(text):
    """('win'|'loss', None), ('cooldown', секунды) или None."""
    t = normalize(text)
    if re.search(r"\bваш клан победил\b", t):
        return "win", None
    if re.search(r"\bваш клан проиграл клану\b", t):
        return "loss", None
    m = re.search(r"\bклан сможет атаковать через(?: (\d+) мин)?(?: (\d+) сек)?", t)
    if m and (m[1] or m[2]):
        return "cooldown", int(m[1] or 0) * 60 + int(m[2] or 0)
    return None


def command(text):
    # в беседах кнопка может присылать "[club1|@bot] текст"
    return normalize(re.sub(r"^\s*\[(club|public)\d+\|[^\]]*\][\s,]*", "", text or ""))


def rid(*parts):
    """Постоянный random_id: VK не создаст дубль при повторной отправке."""
    return (zlib.crc32(":".join(map(str, parts)).encode()) & 0x7FFFFFFF) or 1


def keyboard(rows):
    return json.dumps({"inline": True, "buttons": [
        [{"action": {"type": "text", "label": label[:40]}, "color": "secondary"}
         for label in row] for row in rows]}, ensure_ascii=False)


MENU = keyboard([["Таймер вкл", "Таймер выкл"], ["Интервал", "Мой таймер"],
                 ["Моя статистика"]])


class Core:
    def __init__(self, path, game_bot_id, window=30, attack_button=False,
                 allow_forwards=False):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript(SCHEMA)
        self.lock = threading.RLock()
        self.game, self.window = game_bot_id, window
        self.attack_button, self.allow_forwards = attack_button, allow_forwards

    def one(self, sql, *args):
        return self.db.execute(sql, args).fetchone()

    def run(self, sql, *args):
        return self.db.execute(sql, args)

    def ensure_player(self, user, name):
        with self.lock, self.db:
            self.run("INSERT INTO players(vk_id,name) VALUES(?,?) ON CONFLICT(vk_id) "
                     "DO UPDATE SET name=excluded.name WHERE excluded.name!='Игрок'",
                     user, name)

    def handle(self, msg, is_admin=lambda p, u: False, title=lambda p: None, now=None):
        """Обрабатывает message_new. Возвращает список ответов."""
        now = int(now or time.time())
        with self.lock, self.db:
            peer, user = msg["peer_id"], msg["from_id"]
            key = str(msg.get("conversation_message_id") or msg.get("id"))
            if not self.run("INSERT OR IGNORE INTO seen VALUES(?,?)", peer, key).rowcount:
                return []
            out = []

            def reply(text, kb=MENU):
                out.append({"peer_id": peer, "message": text, "keyboard": kb,
                            "random_id": rid("r", peer, key, len(out))})

            bound = peer >= CHAT_BASE and self.one("SELECT 1 FROM chats WHERE peer=?", peer)
            if user == self.game:
                if bound:
                    self.game_event(peer, msg, now)
                return out
            if user <= 0:
                return out
            cmd = command(msg.get("text"))
            if peer >= CHAT_BASE and cmd == "привязать чат":
                if not is_admin(peer, user):
                    reply("Привязать чат может только администратор беседы.", None)
                else:
                    self.run("INSERT OR REPLACE INTO chats VALUES(?,?)", peer,
                             title(peer) or f"Беседа {peer - CHAT_BASE}")
                    reply("Чат привязан. Таймер у всех выключен, включите свой: «Таймер вкл».")
                return out
            if peer >= CHAT_BASE:
                if not bound:
                    return out
                self.run("INSERT OR IGNORE INTO settings(peer,user) VALUES(?,?)", peer, user)
                if cmd == "клан атака":
                    self.run("INSERT OR IGNORE INTO requests(peer,cmid,user,ts) VALUES(?,?,?,?)",
                             peer, int(key), user, msg.get("date", now))
                if self.allow_forwards:
                    self.forwarded(peer, msg, now)
                self.user_command(cmd, peer, user, now, reply)
            else:
                self.direct(cmd, user, now, reply)
            return out

    def forwarded(self, peer, msg, now):
        """Запасной режим: игрок переслал/процитировал подлинное сообщение игрового бота.
        from_id вложения проставляет сам VK; скопированный текст сюда не попадает."""
        items = [msg.get("reply_message")] + list(msg.get("fwd_messages") or [])
        for m in filter(None, items):
            # peer_id есть не всегда; если есть и чужой, пересылка из другого чата
            if m.get("from_id") != self.game or m.get("peer_id", peer) not in (0, peer):
                continue
            if now - m.get("date", 0) > 600:
                continue
            key = f"fwd:{m.get('date')}:{zlib.crc32(m.get('text', '').encode())}"
            if self.run("INSERT OR IGNORE INTO seen VALUES(?,?)", peer, key).rowcount:
                self.game_event(peer, m, now)

    def game_event(self, peer, msg, now):
        event = parse_game(msg.get("text"))
        if not event:
            return
        ts = msg.get("date", now)
        user = self.author(peer, msg, ts)
        if not user:
            return
        self.run("INSERT OR IGNORE INTO settings(peer,user) VALUES(?,?)", peer, user)
        enabled, minutes = self.one(
            "SELECT enabled,minutes FROM settings WHERE peer=? AND user=?", peer, user)
        kind, seconds = event
        if kind != "cooldown":
            self.run("INSERT INTO attacks VALUES(?,?,?,?)", peer, user, kind == "win", ts)
            seconds = minutes * 60
        if not enabled:
            return
        old = self.one("SELECT started,due,state FROM timers WHERE peer=? AND user=?",
                       peer, user)
        if old:
            if kind == "cooldown" and old[2] != "cancelled" and old[1] > ts:
                return  # таймер ещё идёт (даже если напоминание уже ушло)
            if old[0] > ts:
                return  # запоздавшее событие не заменяет более новое
        self.run("INSERT OR REPLACE INTO timers VALUES(?,?,?,?,'pending')",
                 peer, user, ts, ts + seconds)

    def author(self, peer, msg, ts):
        linked = [msg.get("reply_message")] + list(msg.get("fwd_messages") or [])
        direct = {m["from_id"] for m in linked
                  if m and m.get("from_id", 0) > 0 and command(m.get("text")) == "клан атака"}
        rows = self.db.execute(
            "SELECT cmid,user,state FROM requests WHERE peer=? AND state!='done' "
            "AND ts BETWEEN ? AND ?", (peer, ts - self.window, ts)).fetchall()
        if direct:
            if len(direct) != 1:
                return None
            user = direct.pop()
            self.run("UPDATE requests SET state='done' WHERE rowid=(SELECT rowid FROM requests "
                     "WHERE peer=? AND user=? AND state!='done' ORDER BY ts LIMIT 1)", peer, user)
            return user
        if len(rows) == 1 and rows[0][2] == "open":
            self.run("UPDATE requests SET state='done' WHERE peer=? AND cmid=?", peer, rows[0][0])
            return rows[0][1]
        # неоднозначно: эти запросы нельзя использовать и для следующих ответов
        for cmid, _, _ in rows:
            self.run("UPDATE requests SET state='ambiguous' WHERE peer=? AND cmid=?", peer, cmid)
        return None

    def direct(self, cmd, user, now, reply):
        # Регистрация и приветствие по командам в личных сообщениях.
        if cmd in ("начать", "старт"):
            row = self.one("SELECT name,pid FROM players WHERE vk_id=?", user)
            if row:
                name, pid = row
            else:
                name, pid = "Игрок", None
                self.ensure_player(user, name)
                row = self.one("SELECT name,pid FROM players WHERE vk_id=?", user)
                name, pid = row if row else (name, None)
            chats_count = self.one(
                "SELECT COUNT(*) FROM chats c JOIN settings s ON s.peer=c.peer "
                "WHERE s.user=?", user
            )[0]
            greeting = (
                f"👋 Добро пожаловать, {name}!\\n"
                f"✅ Регистрация завершена. Ваш ID: {pid or 'будет присвоен автоматически'}.\\n\\n"
                "Я помогу отслеживать время до следующей атаки клана.\\n"
            )
            if chats_count:
                greeting += "Выберите действие в меню ниже."
            else:
                greeting += (
                    "Чтобы подключить таймер, добавьте бота в нужную беседу. "
                    "Администратор беседы должен написать «Привязать чат», "
                    "после чего отправьте в беседе «Таймер вкл»."
                )
            reply(greeting, MENU)
            return
        chats = self.db.execute(
            "SELECT c.peer,c.title FROM chats c JOIN settings s ON s.peer=c.peer "
            "WHERE s.user=? ORDER BY c.peer", (user,)).fetchall()
        if not chats:
            reply("Сначала напишите что-нибудь в привязанной беседе.", None)
            return
        listing = "\n".join(f"{i}. {t}" for i, (_, t) in enumerate(chats, 1))
        choose = keyboard([[f"Чат {i}"] for i in range(1, min(len(chats), 6) + 1)])
        m = re.fullmatch(r"чат (\d+)", cmd)
        if m and 0 < int(m[1]) <= len(chats):
            peer, name = chats[int(m[1]) - 1]
            self.run("UPDATE players SET dm_chat=? WHERE vk_id=?", peer, user)
            reply(f"Настраиваем: {name}")
            return
        row = self.one("SELECT dm_chat FROM players WHERE vk_id=?", user)
        peer = row and row[0]
        if len(chats) == 1:
            peer = chats[0][0]
        if cmd.startswith("чат") or peer not in dict(chats):
            reply("Выберите беседу командой «Чат N»:\n" + listing, choose)
        elif not self.user_command(cmd, peer, user, now, reply):
            reply("Команды на кнопках. Сменить беседу: «Чат».")

    def user_command(self, cmd, peer, user, now, reply):
        where = "peer=? AND user=?"
        if cmd in ("таймер вкл", "таймер выкл"):
            on = cmd.endswith("вкл")
            self.run(f"UPDATE settings SET enabled=? WHERE {where}", on, peer, user)
            if not on:
                self.run(f"UPDATE timers SET state='cancelled' WHERE {where}", peer, user)
            reply("Таймер включён. Заработает со следующего сообщения игрового бота."
                  if on else "Таймер выключен, напоминание отменено.")
        elif cmd == "интервал":
            reply("Выберите интервал, минут:",
                  keyboard([[f"Интервал {n}" for n in INTERVALS]]))
        elif m := re.fullmatch(r"интервал (\d+)", cmd):
            if int(m[1]) in INTERVALS:
                self.run(f"UPDATE settings SET minutes=? WHERE {where}", int(m[1]), peer, user)
                reply(f"Интервал: {m[1]} мин. Действует со следующей атаки.")
            else:
                reply("Доступны интервалы: 5, 7, 8, 9, 10.")
        elif cmd == "мой таймер":
            pid, name = self.one("SELECT pid,name FROM players WHERE vk_id=?", user)
            on, mins = self.one(f"SELECT enabled,minutes FROM settings WHERE {where}", peer, user)
            t = self.one(f"SELECT due FROM timers WHERE {where} AND state!='cancelled'", peer, user)
            left = max(0, t[0] - now) if t else 0
            reply(f"{name}\nVK ID: {user}\nID в боте: {pid}\n"
                  f"Таймер: {'вкл' if on else 'выкл'}, интервал {mins} мин.\n" +
                  (f"До атаки: {left // 60}:{left % 60:02d}" if left else "Активного таймера нет."))
        elif cmd == "моя статистика":
            reply(self.stats(peer, user, now))
        else:
            return False
        return True

    def stats(self, peer, user, now):
        day = datetime.fromtimestamp(now, MSK).replace(hour=0, minute=0, second=0, microsecond=0)
        lines = ["Статистика (МСК):"]
        for label, start in (("Сегодня", day),
                             ("Неделя", day - timedelta(days=day.weekday())),
                             ("Месяц", day.replace(day=1))):
            n, w = self.one("SELECT COUNT(*), COALESCE(SUM(won),0) FROM attacks "
                            "WHERE peer=? AND user=? AND ts>=? AND ts<=?",
                            peer, user, int(start.timestamp()), now)
            lines.append(f"{label}: атак {n}, побед {w}, поражений {n - w}")
        return "\n".join(lines)

    def tick(self, send, now=None):
        now = int(now or time.time())
        with self.lock:
            rows = self.db.execute(
                "SELECT t.peer,t.user,t.started,t.due,p.name FROM timers t "
                "JOIN players p ON p.vk_id=t.user WHERE t.state='pending' AND t.due-?<=?",
                (LEAD, now)).fetchall()
        error = None
        for peer, user, started, due, name in rows:
            # под замком: «Таймер выкл» не проскочит между проверкой и отправкой
            with self.lock:
                key = (peer, user, started, due)
                where = "peer=? AND user=? AND started=? AND due=? AND state='pending'"
                if not self.one(f"SELECT 1 FROM timers WHERE {where}", *key):
                    continue
                left = due - now
                spent = max(0, now - started)
                safe = re.sub(r"[\[\]|\n]", "", name)
                head = (f"через {left} сек. можно атаковать" if left > 0
                        else "уже можно атаковать")
                late = (f"\nНапоминание опоздало на {-left // 60} мин. {-left % 60} сек."
                        if left < 0 else "")
                msg = {"peer_id": peer, "random_id": rid("t", *key),
                       "message": f"⚔️ [id{user}|{safe}], {head} другой клан.\n"
                                  f"⏱ Прошло {spent // 60} мин. {spent % 60} сек.\n"
                                  "После окончания таймера используй команду: клан атака" + late}
                if self.attack_button:
                    msg["keyboard"] = keyboard([["клан атака"]])
                try:
                    send(msg)
                except Exception as e:
                    error = e  # остаётся pending; остальные напоминания не блокируем
                    continue
                with self.db:
                    self.run(f"UPDATE timers SET state='sent' WHERE {where}", *key)
        if error:
            raise error
