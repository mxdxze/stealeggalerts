import json
import time
from dataclasses import dataclass
from urllib.request import Request, urlopen

FEED_URL = 'https://live.eggping.com/live.json'
LIVE_URL = 'https://eggping.com/live'
RARITIES = {'secret': 'Secret', 'eternal': 'Eternal', 'divine': 'Divine'}
RANDOM_EVENTS = {
    'bloom': ('Butterfly Bloom', 'Enchanted Forest'),
    'rick': ('Slick Rick', 'Aliens'),
    'surge': ('Alien Tidal Surge', 'Aliens'),
}
SCHEDULED_EVENTS = {
    'eclipse': ('Cosmic Eclipse', 'Alien Lagoon', 25),
    'skyfall': ('Skyfall', 'Stormlands', 0),
}
EVENT_NAMES = {key: event[0] for key, event in (RANDOM_EVENTS | SCHEDULED_EVENTS).items()}
BIOMES = (
    'Forest', 'Lake', 'Desert', 'Jungle', 'Snow', 'Volcano', 'Abyss Ocean', 'Prehistoric',
    'Stormlands', 'Cosmic', 'Cherry Blossom', 'Titan Temple', 'Angels & Demons',
    'Angels', 'Demons', 'Enchanted Forest', 'Aliens', 'Alien Lagoon',
    'Halloween Dimension', 'Rift', 'Frozen Tundra',
)
MAX_AGE = 300


def clean(value):
    return ' '.join(value.split())[:150] if isinstance(value, str) else ''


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


def timestamp(value):
    if type(value) is int and value > 1_000_000_000_000:
        return value // 1000
    return 0


def parse_feed(payload, now):
    if not isinstance(payload, dict) or not isinstance(payload.get('spawns'), list):
        raise ValueError('В ленте отсутствует список спавнов')
    built = timestamp(payload.get('built'))
    if not built or not (now - 600 <= built <= now + 60):
        raise ValueError('Лента устарела или содержит неверное время обновления')

    alerts = []
    for row in payload['spawns']:
        if not isinstance(row, dict):
            continue
        rarity = clean(row.get('rarity')).casefold()
        identity = clean(row.get('id'))
        name = clean(row.get('name'))
        at = timestamp(row.get('at'))
        if rarity not in RARITIES or not (identity and name and at):
            continue
        biome = clean(row.get('biome'))
        facts = row.get('facts')
        place = clean(facts.get('place')) if isinstance(facts, dict) else ''
        locations = tuple(dict.fromkeys(label for label in (biome, place) if label))
        display_place = ' · '.join(locations)
        alerts.append(Alert(f'egg:{identity}', at, at + MAX_AGE, name, display_place,
                            rarity, locations))

    for key, (name, place) in RANDOM_EVENTS.items():
        event = payload.get(key)
        if not isinstance(event, dict):
            continue
        at = timestamp(event.get('at'))
        if at:
            until = timestamp(event.get('until'))
            expires = min(until, at + MAX_AGE) if until else at + MAX_AGE
            alerts.append(Alert(f'event:{key}:{at}', at, expires,
                                name, place, event=key))
    return alerts


def scheduled_alerts(now):
    for key, (name, place, minute) in SCHEDULED_EVENTS.items():
        offset = minute * 60
        at = ((now - offset) // 1800) * 1800 + offset
        yield Alert(f'event:{key}:{at}', at, at + MAX_AGE, name, place,
                    event=key, scheduled=True)


def fetch_alerts():
    request = Request(FEED_URL, headers={'Accept': 'application/json', 'User-Agent': 'StealAnEggTelegramBot/1.0'})
    with urlopen(request, timeout=12) as response:
        payload = json.load(response)
    return parse_feed(payload, int(time.time()))
