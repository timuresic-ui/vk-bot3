import os
import tempfile
import unittest

from core import Core, parse_game

GAME, PEER, A, B, T = -100, 2_000_000_001, 11, 22, 1_800_000_000
WIN = "🏆 Ваш клан победил «Волки»!"
LOSS = "💀 **Ваш  клан** проиграл клану \"Ночь\""
COOL = "клан сможет атаковать через 9 мин. 54 сек. ⚔️"


class Scenarios(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "t.db")
        self.core, self.n, self.sent = Core(self.path, GAME), 0, []
        self.core.ensure_player(A, "Андрей")
        self.core.ensure_player(B, "Борис")
        self.say(A, "Привязать чат", admin=True)
        for u in (A, B):
            self.say(u, "Таймер вкл")

    def say(self, user, text, at=T, admin=False, peer=PEER, **extra):
        self.n += 1
        self.last = dict(peer_id=peer, from_id=user, text=text, date=at,
                         conversation_message_id=self.n, **extra)
        return self.core.handle(self.last, lambda p, u: admin, now=at)

    def attack(self, user, result, at=T):
        self.say(user, "клан атака", at)
        self.say(GAME, result, at + 1)

    def timer(self, user=A):
        return self.core.one("SELECT due,state FROM timers WHERE user=?", user)

    def count(self):
        return self.core.one("SELECT COUNT(*), COALESCE(SUM(won),0) FROM attacks")

    def tick(self, at):
        self.core.tick(self.sent.append, at)

    def test_parse(self):
        self.assertEqual(parse_game(WIN), ("win", None))
        self.assertEqual(parse_game(LOSS), ("loss", None))
        self.assertEqual(parse_game(COOL), ("cooldown", 594))

    def test_win_reminder_and_duplicate(self):
        self.attack(A, WIN)
        self.core.handle(self.last, now=T + 2)
        self.assertEqual(self.count(), (1, 1))
        self.tick(T + 595)
        self.assertEqual(self.sent, [])
        self.tick(T + 596)
        self.tick(T + 597)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("[id11|Андрей], через 5 сек.", self.sent[0]["message"])
        self.assertIn("9 мин. 55 сек.", self.sent[0]["message"])

    def test_loss(self):
        self.say(A, "Интервал 7")
        self.attack(A, LOSS)
        self.assertEqual(self.count(), (1, 0))
        self.assertEqual(self.timer(), (T + 1 + 420, "pending"))

    def test_cooldown_without_and_with_timer(self):
        self.attack(A, COOL)
        self.assertEqual(self.timer(), (T + 1 + 594, "pending"))
        self.assertEqual(self.count(), (0, 0))
        self.attack(A, "клан сможет атаковать через 1 мин. 2 сек.", T + 100)
        self.assertEqual(self.timer(), (T + 1 + 594, "pending"))

    def test_two_players_ambiguous(self):
        self.say(A, "клан атака")
        self.say(B, "клан атака")
        self.say(GAME, WIN, T + 1)
        self.say(GAME, LOSS, T + 2)
        self.assertEqual(self.count(), (0, 0))
        self.assertIsNone(self.timer(A))
        self.assertIsNone(self.timer(B))

    def test_two_players_by_reply(self):
        for u in (A, B):
            self.say(u, "клан атака")
        for u, res in ((B, WIN), (A, LOSS)):
            self.say(GAME, res, T + 1,
                     reply_message={"from_id": u, "text": "клан атака"})
        self.assertEqual(self.count(), (2, 1))
        self.assertTrue(self.timer(A) and self.timer(B))

    def test_off_cancels(self):
        self.attack(A, WIN)
        self.say(A, "Таймер выкл", T + 10)
        self.tick(T + 600)
        self.assertEqual(self.sent, [])

    def test_restart(self):
        self.attack(A, WIN)
        game_msg = self.last
        self.core.db.close()
        self.core = Core(self.path, GAME)
        self.core.handle(game_msg, now=T + 5)
        self.assertEqual(self.count(), (1, 1))
        self.tick(T + 596)
        self.core.db.close()
        self.core = Core(self.path, GAME)
        self.tick(T + 597)
        self.assertEqual(len(self.sent), 1)

    def test_late_reminder_after_downtime(self):
        self.attack(A, WIN)
        self.tick(T + 3600)
        self.tick(T + 3601)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("опоздало на 49 мин. 59 сек.", self.sent[0]["message"])

    def test_event_received_after_downtime(self):
        self.say(A, "клан атака")
        msg = dict(peer_id=PEER, from_id=GAME, text=WIN, date=T + 1,
                   conversation_message_id=999)
        self.core.handle(msg, now=T + 3600)
        self.tick(T + 3600)
        self.assertEqual(len(self.sent), 1)

    def test_failed_send_retries_same_id(self):
        self.attack(A, WIN)
        ids = []

        def fail(m):
            ids.append(m["random_id"])
            raise OSError

        with self.assertRaises(OSError):
            self.core.tick(fail, T + 596)
        self.tick(T + 599)
        self.assertEqual(self.sent[0]["random_id"], ids[0])

    def test_copy_ignored_and_admin_only(self):
        self.say(A, "клан атака")
        self.say(B, WIN)
        self.assertEqual(self.count(), (0, 0))
        other = PEER + 1
        self.say(B, "Привязать чат", peer=other)
        self.assertIsNone(self.core.one("SELECT 1 FROM chats WHERE peer=?", other))

    def test_dm_and_stats(self):
        self.attack(A, WIN)
        out = self.say(A, "Моя статистика", T + 5, peer=A)
        self.assertIn("Сегодня: атак 1, побед 1", out[0]["message"])

    def test_dm_start_registers_and_welcomes_user(self):
        out = self.say(33, "Начать", T + 5, peer=33)
        self.assertEqual(len(out), 1)
        self.assertIn("Регистрация завершена", out[0]["message"])
        self.assertIn("добавьте бота в нужную беседу", out[0]["message"])
        self.assertIsNotNone(self.core.one("SELECT pid FROM players WHERE vk_id=?", 33))

    def test_dm_start_and_start_are_case_insensitive(self):
        for command_text in ("СТАРТ", "начать"):
            out = self.say(A, command_text, T + 6, peer=A)
            self.assertEqual(len(out), 1)
            self.assertIn("Добро пожаловать", out[0]["message"])

    def test_forward_fallback(self):
        self.core.allow_forwards = True
        self.say(A, "клан атака")
        original = {"from_id": GAME, "text": WIN, "date": T + 1}
        self.say(A, "", T + 3, fwd_messages=[original])
        self.say(A, "", T + 4, fwd_messages=[original])
        self.assertEqual(self.count(), (1, 1))


if __name__ == "__main__":
    unittest.main()
