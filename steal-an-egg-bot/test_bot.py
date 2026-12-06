import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from unittest.mock import patch

from bot import Bot, TelegramError, menu
from feed import parse_eggs, parse_events, scheduled_alerts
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
    period = now // 300 * 300
    return {'generated_at': datetime.fromtimestamp(now, timezone.utc).isoformat(),
            'snapshot_period': datetime.fromtimestamp(period, timezone.utc).isoformat(),
            'snapshot_created_at': datetime.fromtimestamp(now, timezone.utc).isoformat(),
            'next_refresh_unix': period + 300, 'high_rarity_waiting': False,
            'high_rarity_records': [
                {'record_key': 'pure-jellyfish', 'display_name': 'Pure Jellyfish Egg',
                 'rarity': 'Secret', 'area_id': 'Light Dark', 'nest_id': 'Slot_001'},
                {'record_key': 'archangel', 'display_name': 'Archangel Egg',
                 'rarity': 'Divine', 'area_id': 'Angel'},
                {'record_key': 'stag', 'display_name': 'Stag Egg', 'rarity': 'Secret', 'area_id': 'Cherry Blossom'},
                {'record_key': 'lunar', 'display_name': 'Eternal Lunar Dragon Egg',
                 'rarity': 'Eternal', 'area_id': 'Cosmic'},
            ], 'world_events': [
                {'event_type': 'ButterflyBloom', 'last_started_at_unix': now, 'duration_seconds': 300, 'biome': ''},
                {'event_type': 'SlickRick', 'last_started_at_unix': now, 'duration_seconds': 180, 'biome': ''},
            ]}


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
        payload = sample(self.now)
        self.alerts = parse_eggs(payload, self.now) + parse_events(payload, self.now)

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
        past = parse_eggs(sample(self.now - 610), self.now - 610)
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
            parse_events(sample(self.now), self.now + 901)
        hour = self.now // 3600 * 3600
        eclipse, skyfall, snowstorm = scheduled_alerts(hour + 25 * 60 + 1)
        self.assertEqual(eclipse.at, hour + 25 * 60)
        self.assertEqual(skyfall.at, hour)
        next_eclipse, next_skyfall, next_snowstorm = scheduled_alerts(hour + 55 * 60 + 1)
        self.assertEqual(next_eclipse.at, hour + 55 * 60)
        self.assertEqual(next_skyfall.at, hour + 30 * 60)
        self.assertEqual(snowstorm.at, hour - 10)
        self.assertEqual(next_snowstorm.at, hour + 30 * 60 - 10)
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

        def fetch(section):
            if section == 'events':
                self.assertTrue(sent.wait(timeout=3), 'Egg delivery waited for event polling to finish')
                return []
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
        records = payload['high_rarity_records']
        records.extend({**records[0], 'record_key': f'biome-{i}', 'area_id': name}
                       for i, name in enumerate(removed + aliases))
        reopened.ingest(parse_eggs(payload, self.now), self.now)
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

    def test_notification_format_escapes_feed_text_and_omits_income(self):
        payload = sample(self.now)
        payload['high_rarity_records'][0]['display_name'] = 'Egg <Rare> & Co'
        egg, *_ = parse_eggs(payload, self.now)
        self.assertEqual(self.bot.alert_text(egg),
                         '🚨 <b>Заспавнилось Secret яйцо!</b>\n\n'
                         '<blockquote>ℹ️ | <b>Название: Egg &lt;Rare&gt; &amp; Co</b>\n'
                         '✨ | <b>Редкость: Secret</b>\n🏝 | <b>Биом: Angels &amp; Demons</b></blockquote>')
        eclipse = next(scheduled_alerts(self.now))
        self.assertIn('Биом: Alien Lagoon', self.bot.alert_text(eclipse))
        bloom = next(alert for alert in self.alerts if alert.event == 'bloom')
        self.assertEqual(self.bot.alert_text(bloom),
                         '🚨 <b>Началось новое событие!</b>\n\n'
                         '<blockquote>ℹ️ | <b>Название: Butterfly Bloom</b>\n'
                         '🏝 | <b>Биом: Enchanted Forest</b></blockquote>')

    def test_eggs_use_only_current_ready_snapshot_and_have_stable_ids(self):
        payload = sample(self.now)
        record = payload['high_rarity_records'][-1]
        record['area_id'] = 'Alien'
        payload['latest_rare_drops'] = [{**record, 'record_key': 'history-only'}]
        first = parse_eggs(payload, self.now)
        self.assertEqual(len(first), 4)
        self.assertEqual(first[-1].locations, ('Aliens',))
        self.assertEqual(parse_eggs(payload, self.now + 20), first)
        self.assertEqual(parse_eggs(payload, payload['next_refresh_unix']), [])
        next_period = parse_eggs(sample(self.now + 300), self.now + 300)
        self.assertNotEqual(first[0].id, next_period[0].id)
        self.assertEqual(parse_eggs({**payload, 'high_rarity_waiting': True}, self.now), [])

    def test_tundra_is_selectable_and_matches_pluvarion_eggs(self):
        tundra = location_key('Tundra')
        self.assertEqual(self.storage.locations()[tundra], 'Tundra')
        self.assertNotIn(location_key('Frozen Tundra'), self.storage.locations())
        self.storage.set_enabled(10, True)
        self.storage.update_filter(10, 'location', tundra, True)
        payload = sample(self.now)
        payload['high_rarity_records'][0]['area_id'] = 'Tundra'
        self.storage.ingest(parse_eggs(payload, self.now), self.now)
        self.bot.deliver()
        self.assertEqual(len(self.telegram.sent), 1)
        self.assertIn('Биом: Tundra', self.telegram.sent[0][1])

    def test_source_switch_keeps_legacy_queue_and_skips_already_visible_eggs(self):
        self.storage.set_enabled(10, True)
        egg = next(alert for alert in self.alerts if alert.rarity == 'secret')
        self.storage.ingest([egg], self.now)
        with self.storage.db:
            row = self.storage.db.execute('SELECT payload FROM seen WHERE id = ?', (egg.id,)).fetchone()
            payload = {**json.loads(row[0]), 'income': 225000000}
            self.storage.db.execute('UPDATE seen SET payload = ? WHERE id = ?', (json.dumps(payload), egg.id))
            self.storage.db.execute("DELETE FROM metadata WHERE key = 'pluvarion_since'")
        self.clock.return_value += 10
        reopened = Storage(self.path)
        self.addCleanup(reopened.db.close)
        reopened.ingest(self.alerts[:4], self.now + 10)
        self.assertEqual([queued.id for _, queued in reopened.pending(self.now + 10)], [egg.id])


if __name__ == '__main__':
    unittest.main()
