import tempfile
import time
import unittest
from datetime import timezone
from pathlib import Path
from unittest.mock import patch

from bot import Bot, TelegramError, menu
from feed import parse_feed, scheduled_alerts
from storage import Storage, location_key


class FakeTelegram:
    def __init__(self):
        self.sent = []
        self.calls = []
        self.error = None

    def send(self, chat_id, text, **fields):
        if self.error:
            raise self.error
        self.sent.append((chat_id, text, fields))

    def call(self, method, **fields):
        self.calls.append((method, fields))


def sample(now):
    return {'built': now * 1000, 'spawns': [
        {'id': '1577465682545737872:1', 'at': now * 1000, 'name': 'Pure Jellyfish Egg',
         'rarity': 'secret', 'biome': 'Angels & Demons', 'facts': {'place': 'Angels'}},
        {'id': '1577453102150459394:0', 'at': now * 1000, 'name': 'Archangel Egg',
         'rarity': 'divine', 'biome': 'Angels & Demons', 'facts': {'place': 'Angels'}},
        {'id': '1577465682545737872:0', 'at': now * 1000, 'name': 'Stag Egg',
         'rarity': 'secret', 'biome': 'Cherry Blossom', 'facts': {'place': 'Cherry Blossom'}},
        {'id': 'eternal-fixture', 'at': now * 1000, 'name': 'Eternal Lunar Dragon Egg',
         'rarity': 'eternal', 'biome': 'Cosmic'},
    ], 'bloom': {'at': now * 1000}, 'rick': {'at': now * 1000, 'until': (now + 180) * 1000}}


class BotTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'test.sqlite3'
        self.now = 1_796_167_500
        clock = patch('time.time', return_value=self.now)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.storage = Storage(self.path)
        self.addCleanup(self.storage.db.close)
        self.telegram = FakeTelegram()
        self.bot = Bot(self.telegram, self.storage, timezone.utc)
        self.alerts = parse_feed(sample(self.now), self.now)

    def test_selects_both_egg_filters_and_independent_events(self):
        self.storage.set_enabled(10, True)
        self.storage.update_filter(10, 'rarity', 'secret', False)
        self.storage.update_filter(10, 'rarity', 'eternal', False)
        self.storage.update_filter(10, 'location', location_key('Angels'), True)
        self.storage.update_filter(10, 'event', 'rick', False)
        self.storage.set_enabled(20, True)
        self.storage.ingest(self.alerts, self.now)
        self.bot.deliver()
        texts = [text for chat, text, _ in self.telegram.sent if chat == 10]
        self.assertEqual(len(texts), 2)
        self.assertTrue(any('Archangel Egg' in text for text in texts))
        self.assertTrue(any('Butterfly Bloom' in text for text in texts))
        self.assertEqual(sum(chat == 20 for chat, *_ in self.telegram.sent), 6)

    def test_reads_buttons_and_restores_filters_after_reopen(self):
        chat = {'id': 42, 'type': 'private'}
        self.bot.handle({'message': {'chat': chat, 'text': '/start'}})
        self.assertIn('reply_markup', self.telegram.sent[0][2])
        self.bot.handle({'callback_query': {'id': 'c', 'data': 'set:event:rick:0',
                                          'message': {'chat': chat, 'message_id': 123}}})
        self.assertEqual([method for method, _ in self.telegram.calls],
                         ['answerCallbackQuery', 'editMessageText'])
        reopened = Storage(self.path)
        self.addCleanup(reopened.db.close)
        self.assertEqual(reopened.chat(42)[0]['event'], ['bloom'])
        _, keys = menu(reopened, 42, 'location')
        self.assertTrue(all(len(item['callback_data'].encode()) <= 64 for row in keys for item in row))
        self.bot.handle({'message': {'chat': chat, 'text': '/stop'}})
        self.assertIsNone(self.storage.chat(42)[1])

    def test_history_and_duplicates_across_restart(self):
        self.storage.set_enabled(10, True)
        past = parse_feed(sample(self.now - 10), self.now)
        self.storage.ingest(past, self.now)
        self.assertEqual(self.storage.pending(self.now), [])
        self.storage.ingest(self.alerts, self.now)
        self.bot.deliver()
        reopened = Storage(self.path)
        self.addCleanup(reopened.db.close)
        reopened.ingest(self.alerts, self.now + 60)
        self.assertEqual(reopened.pending(self.now + 60), [])
        self.assertEqual(len(self.telegram.sent), 6)

    def test_network_retry_and_updated_filter(self):
        self.storage.set_enabled(10, True)
        self.storage.ingest(self.alerts, self.now)
        self.telegram.error = TelegramError(429, retry_after=20)
        with self.assertLogs('egg_bot', level='WARNING'):
            self.bot.deliver()
        self.assertEqual(self.telegram.sent, [])
        self.storage.update_filter(10, 'rarity', 'secret', False)
        self.telegram.error = None
        self.clock.return_value += 20
        self.bot.deliver()
        self.assertEqual(len(self.telegram.sent), 4)
        self.assertFalse(any('🥚 Secret' in text for _, text, _ in self.telegram.sent))

    def test_old_eggs_and_ended_events_expire(self):
        self.storage.set_enabled(10, True)
        late = self.now + 200
        self.storage.ingest(self.alerts, late)
        self.assertNotIn('rick', [alert.event for _, alert in self.storage.pending(late)])
        self.assertEqual(self.storage.pending(self.now + 301), [])

    def test_schedule_and_stale_feed(self):
        with self.assertRaises(ValueError):
            parse_feed(sample(self.now), self.now + 901)
        hour = self.now // 3600 * 3600
        eclipse, skyfall = scheduled_alerts(hour + 25 * 60 + 1)
        self.assertEqual(eclipse.at, hour + 25 * 60)
        self.assertEqual(skyfall.at, hour)
        next_eclipse, next_skyfall = scheduled_alerts(hour + 55 * 60 + 1)
        self.assertEqual(next_eclipse.at, hour + 55 * 60)
        self.assertEqual(next_skyfall.at, hour + 30 * 60)
        self.assertIn('по расписанию', self.bot.alert_text(eclipse))


if __name__ == '__main__':
    unittest.main()
