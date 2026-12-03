import json
import tempfile
import time
import unittest
from datetime import timezone
from pathlib import Path
from threading import Event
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
         'rarity': 'secret', 'biome': 'Angels & Demons', 'facts': {'place': 'Angels', 'income': 225000000}},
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
        self.storage.update_filter(10, 'location', location_key('Angels & Demons'), True)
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
        _, keys = menu(reopened, 42, 'eggs')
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
        self.assertFalse(any('Заспавнилось Secret яйцо' in text for _, text, _ in self.telegram.sent))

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
        self.assertIn('По расписанию', self.bot.alert_text(eclipse))

    def test_eclipse_filter_can_be_enabled_mid_round(self):
        hour = self.now // 3600 * 3600
        at = hour + (55 if self.now >= hour + 25 * 60 else 25) * 60
        self.clock.return_value = at
        self.storage.set_enabled(10, True)
        self.storage.ingest(scheduled_alerts(at), at)
        self.assertEqual(self.storage.pending(at), [])

        self.clock.return_value = at + 20
        self.storage.update_filter(10, 'event', 'eclipse', True)
        self.storage.ingest(scheduled_alerts(at + 20), at + 20)
        self.bot.deliver()
        self.assertIn('Событие уже идёт!', self.telegram.sent[0][1])
        self.assertIn('Cosmic Eclipse', self.telegram.sent[0][1])

        reopened = Storage(self.path)
        self.addCleanup(reopened.db.close)
        reopened.set_enabled(10, False)
        reopened.set_enabled(10, True)
        reopened.ingest(scheduled_alerts(at + 60), at + 60)
        self.assertEqual(reopened.pending(at + 60), [])

    def test_eclipse_can_notify_after_first_start_during_round(self):
        hour = self.now // 3600 * 3600
        now = hour + 55 * 60 + 30
        self.clock.return_value = now
        store = Storage(self.path.parent / 'new.sqlite3')
        self.addCleanup(store.db.close)
        store.set_enabled(10, True)
        store.update_filter(10, 'event', 'eclipse', True)
        store.ingest(scheduled_alerts(now), now)
        (chat, alert), = store.pending(now)
        self.assertEqual((chat, alert.event), (10, 'eclipse'))
        self.assertEqual(store.pending(now + 270), [])

    def test_eclipse_is_sent_at_both_scheduled_starts(self):
        hour = self.now // 3600 * 3600 + 3600
        self.storage.set_enabled(10, True)
        self.storage.update_filter(10, 'event', 'eclipse', True)
        for minute in (25, 55):
            at = hour + minute * 60
            for now in (at - 1, at, at + 1):
                self.clock.return_value = now
                self.storage.ingest(scheduled_alerts(now), now)
                self.bot.deliver()
        self.assertEqual(len(self.telegram.sent), 2)
        self.assertTrue(all('Началось новое событие!' in text for _, text, _ in self.telegram.sent))

    def test_new_egg_is_sent_while_telegram_long_poll_is_waiting(self):
        started = Event()
        sent = Event()
        self.storage.set_enabled(10, True)
        egg = next(alert for alert in self.alerts if alert.rarity == 'secret')

        def wait_for_updates(method, **fields):
            self.assertEqual(method, 'getUpdates')
            started.set()
            self.assertTrue(sent.wait(timeout=3), 'Egg delivery waited for Telegram polling to finish')
            raise TelegramError(409)

        def fetch():
            self.assertTrue(started.wait(timeout=2))
            return [egg]

        def send(chat_id, text, **fields):
            self.assertEqual(chat_id, 10)
            self.assertIn(egg.name, text)
            self.assertEqual(fields, {'parse_mode': 'HTML'})
            sent.set()

        with patch.object(self.telegram, 'call', side_effect=wait_for_updates), \
             patch.object(self.telegram, 'send', side_effect=send), patch('bot.fetch_alerts', side_effect=fetch):
            with self.assertRaises(TelegramError) as raised:
                self.bot.run(5)
        self.assertEqual(raised.exception.code, 409)

    def test_existing_settings_merge_and_removed_biomes_stay_out_of_egg_menu(self):
        self.storage.set_enabled(10, True)
        self.storage.set_enabled(20, True)
        removed = ('Alien Lagoon', 'Frozen Tundra', 'Halloween Dimension', 'Rift')
        aliases = ('Angel & Demons', 'Angels', 'Demons')
        self.storage.db.executemany('INSERT INTO locations VALUES (?, ?)',
                                    [(location_key(name), name) for name in removed + aliases])
        selected = [location_key(name) for name in removed + aliases + ('Cherry Blossom',)]
        prefs, _ = self.storage.chat(10)
        prefs['location'] = selected
        self.storage.db.execute('UPDATE chats SET prefs = ? WHERE id = 10', (json.dumps(prefs),))
        prefs['location'] = [location_key('Rift')]
        self.storage.db.execute('UPDATE chats SET prefs = ? WHERE id = 20', (json.dumps(prefs),))
        self.storage.db.commit()

        reopened = Storage(self.path)
        self.addCleanup(reopened.db.close)
        self.assertEqual(reopened.chat(10)[0]['location'],
                         [location_key('Angels & Demons'), location_key('Cherry Blossom')])
        self.assertEqual(reopened.chat(20)[0]['location'], [])
        payload = sample(self.now)
        payload['spawns'].extend({**payload['spawns'][0], 'id': f'biome-{i}', 'biome': name,
                                  'facts': {'place': name}} for i, name in enumerate(removed + aliases))
        reopened.ingest(parse_feed(payload, self.now), self.now)
        _, rows = menu(reopened, 10, 'eggs')
        self.assertEqual([item['text'] for item in rows[0]], ['✅ Secret', '✅ Eternal', '✅ Divine'])
        labels = [item['text'].split(' ', 1)[1] for row in rows for item in row]
        self.assertEqual(labels.count('Angels & Demons'), 1)
        self.assertTrue(set(removed + aliases).isdisjoint(labels))
        self.assertEqual(sum(alert.rarity == 'secret' and 'Angels & Demons' in alert.locations
                             for chat, alert in reopened.pending(self.now) if chat == 10), 4)

    def test_egg_filter_buttons_stay_on_combined_page(self):
        chat = {'id': 42, 'type': 'private'}
        for data in ('menu:location', 'set:rarity:secret:0', f'set:location:{location_key("Demons")}:1'):
            self.bot.handle({'callback_query': {'id': 'c', 'data': data,
                                               'message': {'chat': chat, 'message_id': 123}}})
            method, update = self.telegram.calls[-1]
            self.assertEqual(method, 'editMessageText')
            self.assertIn('Фильтры яиц', update['text'])
        filters, _ = self.storage.chat(42)
        self.assertNotIn('secret', filters['rarity'])
        self.assertEqual(filters['location'], [location_key('Angels & Demons')])

    def test_notification_format_escapes_feed_text_and_displays_income(self):
        payload = sample(self.now)
        payload['spawns'][0]['name'] = 'Egg <Rare> & Co'
        egg, other, *_ = parse_feed(payload, self.now)
        self.assertEqual(self.bot.alert_text(egg),
                         '🚨 <b>Заспавнилось Secret яйцо!</b>\n\n'
                         '<blockquote>ℹ️ | <b>Название: Egg &lt;Rare&gt; &amp; Co</b>\n'
                         '✨ | <b>Редкость: Secret</b>\n🏝 | <b>Биом: Angels &amp; Demons</b>\n'
                         '💰 | <b>Доход: $225M/s</b></blockquote>')
        self.assertIn('Доход: Нет данных', self.bot.alert_text(other))
        eclipse = next(scheduled_alerts(self.now))
        self.assertIn('Биом: Alien Lagoon', self.bot.alert_text(eclipse))
        bloom = next(alert for alert in self.alerts if alert.event == 'bloom')
        self.assertEqual(self.bot.alert_text(bloom),
                         '🚨 <b>Началось новое событие!</b>\n\n'
                         '<blockquote>ℹ️ | <b>Название: Butterfly Bloom</b>\n'
                         '🏝 | <b>Биом: Enchanted Forest</b></blockquote>')


if __name__ == '__main__':
    unittest.main()
