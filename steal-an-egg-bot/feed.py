import json
import time
from dataclasses import dataclass
from datetime import datetime
from urllib.request import Request, urlopen

FEED_URL = 'https://pluvarion.com/api/v1/games/steal-an-egg/stock/'
HIGH_RARITY_URL = FEED_URL + '?section=high-rarity'
RARITIES = {'secret': 'Secret', 'eternal': 'Eternal', 'divine': 'Divine'}
RANDOM_EVENTS = {
    'bloom': ('Butterfly Bloom', 'Enchanted Forest'),
    'rick': ('Slick Rick', 'Aliens'),
    'surge': ('Alien Tidal Surge', 'Aliens'),
}
SCHEDULED_EVENTS = {
    'eclipse': ('Cosmic Eclipse', 'Alien Lagoon', 1500),
    'skyfall': ('Skyfall', 'Stormlands', 0),
    'snowstorm': ('Snowstorm', 'Tundra', 1790),
}
SOURCE_EVENTS = {'butterflybloom': 'bloom', 'slickrick': 'rick',
                 'alientidalsurge': 'surge', 'tidalsurge': 'surge'}
EVENT_NAMES = {key: event[0] for key, event in (RANDOM_EVENTS | SCHEDULED_EVENTS).items()}
BIOMES = (
    'Forest', 'Lake', 'Desert', 'Jungle', 'Snow', 'Volcano', 'Abyss Ocean', 'Prehistoric',
    'Stormlands', 'Cosmic', 'Cherry Blossom', 'Titan Temple', 'Angels & Demons',
    'Enchanted Forest', 'Aliens',
)
ANGELS_BIOME = 'Angels & Demons'
ANGELS_ALIASES = {'angel', 'angels', 'demon', 'demons', 'light dark',
                  'angel & demons', 'angels & demons', 'angels and demons'}
EXCLUDED_EGG_BIOMES = {'alien lagoon', 'frozen tundra', 'tundra', 'halloween dimension', 'rift'}
MAX_AGE = 300


def clean(value):
    return ' '.join(value.split())[:150] if isinstance(value, str) else ''


def egg_biome(value):
    label = clean(value)
    key = label.casefold()
    if key in EXCLUDED_EGG_BIOMES:
        return ''
    if key == 'alien':
        return 'Aliens'
    return ANGELS_BIOME if key in ANGELS_ALIASES else label


@dataclass(frozen=True)
class Alert:
    id: str
    at: int
    expires: int
    name: str
    place: str
    rarity: str = ''
    locations: tuple = ()
    event: str = ''
    scheduled: bool = False


def iso_timestamp(value):
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
            return int(stamp.timestamp()) if stamp.tzinfo else 0
        except (ValueError, OverflowError):
            pass
    return 0


def parse_eggs(payload, now):
    if not isinstance(payload, dict) or not isinstance(payload.get('high_rarity_records'), list):
        raise ValueError('Pluvarion не вернул High Rarity Now')
    refresh = payload.get('next_refresh_unix')
    if type(refresh) is not int or not now - MAX_AGE < refresh <= now + MAX_AGE + 60:
        raise ValueError('Pluvarion вернул устаревший таймер обновления')
    if payload.get('high_rarity_waiting') or now >= refresh:
        return []
    period = iso_timestamp(payload.get('snapshot_period')) or refresh - MAX_AGE
    if not refresh - MAX_AGE <= period <= now:
        return []
    created = iso_timestamp(payload.get('snapshot_created_at'))
    at = created if period <= created <= now else period

    alerts = []
    for row in payload['high_rarity_records']:
        if not isinstance(row, dict):
            continue
        rarity = clean(row.get('rarity')).casefold()
        key = clean(row.get('record_key'))
        name = clean(row.get('display_name'))
        if rarity not in RARITIES or not (key and name):
            continue
        area = clean(row.get('area_id'))
        biome = egg_biome(area)
        nest = clean(row.get('nest_id'))
        identity = f'egg:pluvarion:{period}:{key}:{area}:{nest}'
        alerts.append(Alert(identity, at, refresh, name, biome or area,
                            rarity, (biome,) if biome else ()))
    return alerts


def parse_events(payload, now):
    if not isinstance(payload, dict) or not isinstance(payload.get('world_events'), list):
        raise ValueError('Pluvarion не вернул данные Next Refresh')
    generated = iso_timestamp(payload.get('generated_at'))
    if not now - 600 <= generated <= now + 60:
        raise ValueError('Данные событий Pluvarion устарели')
    alerts = []
    for event in payload['world_events']:
        if not isinstance(event, dict):
            continue
        event_type = ''.join(c for c in clean(event.get('event_type')).casefold() if c.isalnum())
        key = SOURCE_EVENTS.get(event_type)
        at = event.get('last_started_at_unix')
        if key is None or type(at) is not int or not 0 < at <= now:
            continue
        name, place = RANDOM_EVENTS[key]
        duration = event.get('duration_seconds')
        duration = min(duration, MAX_AGE) if type(duration) is int and duration > 0 else MAX_AGE
        if now < at + duration:
            biome = clean(event.get('biome'))
            alerts.append(Alert(f'event:{key}:{at}', at, at + duration, name,
                                egg_biome(biome) or biome or place, event=key))
    return alerts


def scheduled_alerts(now):
    for key, (name, place, offset) in SCHEDULED_EVENTS.items():
        at = ((now - offset) // 1800) * 1800 + offset
        yield Alert(f'event:{key}:{at}', at, at + MAX_AGE, name, place,
                    event=key, scheduled=True)


def fetch_alerts(section):
    url, parse = (HIGH_RARITY_URL, parse_eggs) if section == 'eggs' else (FEED_URL, parse_events)
    request = Request(url, headers={'Accept': 'application/json', 'Cache-Control': 'no-cache',
                                    'User-Agent': 'StealAnEggTelegramBot/1.0'})
    with urlopen(request, timeout=12) as response:
        payload = json.load(response)
    return parse(payload, int(time.time()))
