"""Запуск: python bot.py [--probe]"""
import json
import logging
import os
import sys
import threading
import time
import urllib.parse
import urllib.request

from core import CHAT_BASE, Core

log = logging.getLogger("timer")


def load_env(path=".env"):
    if os.path.exists(path):
        with open(path, encoding="utf-8-sig") as f:
            for line in f:
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())


def post(url, data, timeout):
    body = urllib.parse.urlencode(data).encode()
    with urllib.request.urlopen(url, body, timeout=timeout) as r:
        return json.load(r)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    load_env()
    env = os.environ
    token = env["VK_TOKEN"]
    # Главный администратор задаётся числовым VK ID в .env.
    owner_vk_id = int(env.get("OWNER_VK_ID", "0") or 0)
    probe = "--probe" in sys.argv

    def api(method, **params):
        params.update(access_token=token, v="5.199")
        r = post("https://api.vk.com/method/" + method, params, 10)
        if "error" in r:
            raise RuntimeError(f"{method}: {r['error']['error_code']} {r['error']['error_msg']}")
        return r["response"]

    def send(msg):
        api("messages.send", **{k: v for k, v in msg.items() if v is not None})

    def is_admin(peer, user):
        # Владелец бота имеет права главного администратора во всех беседах.
        if owner_vk_id and int(user) == owner_vk_id:
            return True
        try:
            items = api("messages.getConversationMembers", peer_id=peer)["items"]
        except Exception as e:  # обычно: бот не назначен администратором беседы
            log.warning("Не удалось проверить админа: %s", e)
            return False
        return any(m["member_id"] == user and (m.get("is_admin") or m.get("is_owner"))
                   for m in items)

    def title(peer):
        try:
            return api("messages.getConversationsById", peer_ids=peer)[
                "items"][0]["chat_settings"]["title"]
        except Exception:
            return None

    def game_bot_id(value):
        """Число (-123) или короткий адрес сообщества (gorillabot)."""
        if value.lstrip("-").isdigit():
            return -abs(int(value))
        r = api("groups.getById", group_id=value)
        found = r["groups"] if isinstance(r, dict) else r
        log.info("Игровой бот %s: ID -%s", value, found[0]["id"])
        return -found[0]["id"]

    group = env.get("VK_GROUP_ID", "").lstrip("-")
    if not group:  # без group_id VK возвращает сообщество, которому принадлежит ключ
        r = api("groups.getById")
        group = (r["groups"] if isinstance(r, dict) else r)[0]["id"]
        log.info("ID сообщества бота: %s", group)
    group = int(group)

    core = Core(env.get("DB_PATH", "timer.db"), game_bot_id(env.get("GAME_BOT_ID", "gorillabot")),
                int(env.get("MATCH_WINDOW", 30)), env.get("ATTACK_BUTTON") == "1",
                env.get("ALLOW_FORWARDS") == "1")

    def scheduler():
        while True:
            try:
                core.tick(send)
                time.sleep(0.5)
            except Exception:
                log.exception("Ошибка напоминания")
                time.sleep(3)

    caught_up = False

    server, names = None, {}
    saved = core.one("SELECT value FROM meta WHERE key='ts'")
    ts = saved[0] if saved else None
    log.info("Запущен%s", " в режиме проверки" if probe else "")
    while True:
        try:
            if not server:
                server = api("groups.getLongPollServer", group_id=group)
                ts = ts or server["ts"]
            r = post(server["server"], {"act": "a_check", "key": server["key"],
                                        "ts": ts,
                                        "wait": 25 if caught_up else 0}, 35)
            if "failed" in r:
                if r["failed"] == 1:
                    ts = r["ts"]
                else:
                    if r["failed"] == 3:
                        ts = None
                    server = None
                continue
            for update in r["updates"]:
                if update["type"] != "message_new":
                    continue
                msg = update["object"]["message"]
                if probe:
                    print(json.dumps(msg, ensure_ascii=False, indent=2), flush=True)
                    continue
                try:
                    user = msg["from_id"]
                    if 0 < user < CHAT_BASE:
                        if user not in names:
                            try:
                                names[user] = api("users.get", user_ids=user)[0]["first_name"]
                            except Exception:
                                log.warning("Не получено имя id%s", user)
                        core.ensure_player(user, names.get(user, "Игрок"))
                    for answer in core.handle(msg, is_admin, title):
                        send(answer)
                except Exception:
                    log.exception("Ошибка обработки сообщения")
            ts = r["ts"]
            if not caught_up and not r["updates"]:
                caught_up = True
                if not probe:
                    threading.Thread(target=scheduler, daemon=True).start()
            if not probe:
                with core.lock, core.db:
                    core.run("INSERT OR REPLACE INTO meta VALUES('ts',?)", ts)
        except Exception:
            log.exception("Ошибка Long Poll")
            server = None
            time.sleep(3)


if __name__ == "__main__":
    main()
