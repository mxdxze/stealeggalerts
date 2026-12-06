import hashlib
import json
import sqlite3
import time
from dataclasses import asdict

from feed import ANGELS_ALIASES, ANGELS_BIOME, EXCLUDED_EGG_BIOMES, Alert, BIOMES, EVENT_NAMES, RARITIES, egg_biome


def location_key(name):
    return hashlib.sha256(name.casefold().encode()).hexdigest()[:16]


MERGED_LOCATION_KEYS = {location_key(label): location_key(ANGELS_BIOME) for label in ANGELS_ALIASES}
EXCLUDED_LOCATION_KEYS = {location_key(label) for label in EXCLUDED_EGG_BIOMES}


def default_filters():
    return {'rarity': list(RARITIES), 'location': None, 'event': ['bloom', 'rick']}


def matches(alert, filters):
    if alert.event:
        return alert.event in filters['event']
    selected = filters['location']
    return alert.rarity in filters['rarity'] and (
        selected is None or any(location_key(label) in selected
                                for place in alert.locations if (label := egg_biome(place)))
    )


class Storage:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
            PRAGMA journal_mode = WAL;
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS chats (
                id INTEGER PRIMARY KEY, prefs TEXT NOT NULL, enabled_since INTEGER
            );
            CREATE TABLE IF NOT EXISTS locations (key TEXT PRIMARY KEY, name TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS seen (
                id TEXT PRIMARY KEY, at INTEGER NOT NULL, payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS outbox (
                chat INTEGER NOT NULL REFERENCES chats(id),
                alert TEXT NOT NULL REFERENCES seen(id) ON DELETE CASCADE,
                expires INTEGER NOT NULL, next_try INTEGER NOT NULL,
                PRIMARY KEY (chat, alert)
            );
            CREATE TABLE IF NOT EXISTS scheduled_deliveries (
                chat INTEGER NOT NULL REFERENCES chats(id),
                alert TEXT NOT NULL REFERENCES seen(id) ON DELETE CASCADE,
                PRIMARY KEY (chat, alert)
            );
            CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
        ''')
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO metadata VALUES (?, ?)', ('since', int(time.time())))
            self.db.execute('INSERT OR IGNORE INTO metadata VALUES (?, ?)', ('pluvarion_since', int(time.time())))
            self.add_locations(BIOMES)
            self.migrate_locations()

    def migrate_locations(self):
        obsolete = EXCLUDED_LOCATION_KEYS | (MERGED_LOCATION_KEYS.keys() - {location_key(ANGELS_BIOME)})
        self.db.executemany('DELETE FROM locations WHERE key = ?', ((key,) for key in obsolete))
        self.db.execute('UPDATE locations SET name = ? WHERE key = ?',
                        (ANGELS_BIOME, location_key(ANGELS_BIOME)))
        for row in self.db.execute('SELECT id, prefs FROM chats').fetchall():
            filters = json.loads(row['prefs'])
            selected = filters['location']
            if selected is None:
                continue
            normalized = list(dict.fromkeys(MERGED_LOCATION_KEYS.get(key, key) for key in selected
                                            if key not in EXCLUDED_LOCATION_KEYS))
            if normalized != selected:
                filters['location'] = normalized
                self.db.execute('UPDATE chats SET prefs = ? WHERE id = ?',
                                (json.dumps(filters), row['id']))

    def add_locations(self, labels):
        self.db.executemany('INSERT OR IGNORE INTO locations VALUES (?, ?)',
                            ((location_key(name), name) for label in labels if (name := egg_biome(label))))

    def locations(self):
        return dict(self.db.execute('SELECT key, name FROM locations ORDER BY name COLLATE NOCASE'))

    def chat(self, chat_id):
        row = self.db.execute('SELECT prefs, enabled_since FROM chats WHERE id = ?', (chat_id,)).fetchone()
        if row:
            return json.loads(row['prefs']), row['enabled_since']
        return default_filters(), None

    def set_enabled(self, chat_id, enabled):
        filters, since = self.chat(chat_id)
        since = (since or int(time.time())) if enabled else None
        with self.db:
            self.db.execute('''INSERT INTO chats VALUES (?, ?, ?)
                               ON CONFLICT(id) DO UPDATE SET enabled_since = excluded.enabled_since''',
                            (chat_id, json.dumps(filters), since))
            if not enabled:
                self.db.execute('DELETE FROM outbox WHERE chat = ?', (chat_id,))

    def update_filter(self, chat_id, group, key, enable):
        filters, since = self.chat(chat_id)
        if group == 'location':
            key = MERGED_LOCATION_KEYS.get(key, key)
        if group == 'location' and key == 'all':
            filters[group] = None
        else:
            allowed = {'rarity': RARITIES, 'event': EVENT_NAMES, 'location': self.locations()}
            if group not in allowed or key not in allowed[group]:
                return
            selections = filters[group] or []
            if enable and key not in selections:
                selections.append(key)
            if not enable and key in selections:
                selections.remove(key)
            filters[group] = selections
        with self.db:
            self.db.execute('''INSERT INTO chats VALUES (?, ?, ?)
                               ON CONFLICT(id) DO UPDATE SET prefs = excluded.prefs''',
                            (chat_id, json.dumps(filters), since))

    def ingest(self, alerts, now):
        alerts = sorted(alerts, key=lambda alert: alert.at)
        since = dict(self.db.execute("SELECT key, value FROM metadata"))
        with self.db:
            self.db.execute('DELETE FROM outbox WHERE expires <= ?', (now,))
            self.db.execute('DELETE FROM seen WHERE at < ?', (now - 86400,))
            self.add_locations(label for alert in alerts for label in alert.locations)
            subscribers = [(row['id'], json.loads(row['prefs']), row['enabled_since']) for row in
                           self.db.execute('SELECT * FROM chats WHERE enabled_since IS NOT NULL')]
            for alert in alerts:
                cutoff = since['pluvarion_since'] if alert.id.startswith('egg:pluvarion:') else since['since']
                if not alert.at <= now < alert.expires or (not alert.scheduled and alert.at < cutoff):
                    continue
                inserted = self.db.execute('INSERT OR IGNORE INTO seen VALUES (?, ?, ?)',
                                           (alert.id, alert.at, json.dumps(asdict(alert))))
                if alert.scheduled:
                    # Check each chat against the active round, including newly enabled filters.
                    self.db.executemany('''INSERT OR IGNORE INTO outbox
                        SELECT ?, ?, ?, ? WHERE NOT EXISTS (
                            SELECT 1 FROM scheduled_deliveries WHERE chat = ? AND alert = ?
                        )''', ((chat_id, alert.id, alert.expires, now, chat_id, alert.id)
                               for chat_id, prefs, _ in subscribers if matches(alert, prefs)))
                    continue
                if inserted.rowcount:
                    self.db.executemany('INSERT INTO outbox VALUES (?, ?, ?, ?)',
                                        ((chat_id, alert.id, alert.expires, now)
                                         for chat_id, prefs, subscribed in subscribers
                                         if alert.at >= subscribed and matches(alert, prefs)))

    def pending(self, now):
        rows = self.db.execute('''SELECT outbox.chat, seen.payload FROM outbox
                                  JOIN seen ON seen.id = outbox.alert
                                  WHERE outbox.next_try <= ? AND outbox.expires > ?
                                  ORDER BY outbox.next_try, seen.at LIMIT 30''', (now, now))
        alerts = []
        for row in rows:
            payload = json.loads(row['payload'])
            payload.pop('income', None)  # Queued eggs from older releases included this field.
            alerts.append((row['chat'], Alert(**payload)))
        return alerts

    def finish(self, chat_id, alert_id, retry_at=None, record_scheduled=False):
        with self.db:
            if retry_at is None:
                if record_scheduled:
                    self.db.execute('INSERT OR IGNORE INTO scheduled_deliveries VALUES (?, ?)',
                                    (chat_id, alert_id))
                self.db.execute('DELETE FROM outbox WHERE chat = ? AND alert = ?', (chat_id, alert_id))
            else:
                self.db.execute('UPDATE outbox SET next_try = ? WHERE chat = ? AND alert = ?',
                                (retry_at, chat_id, alert_id))
