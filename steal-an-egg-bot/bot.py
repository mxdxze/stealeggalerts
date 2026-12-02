import argparse
import json
import logging
import os
import re
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from feed import EVENT_NAMES, FEED_URL, LIVE_URL, RARITIES, fetch_alerts, scheduled_alerts
from storage import Storage, matches

ROOT = Path(__file__).resolve().parent
TITLES = {'rarity': 'Редкость яйца', 'location': 'Локации яиц', 'event': 'Игровые события'}
LOG = logging.getLogger('egg_bot')
DEFAULT_POLL_SECONDS = 5


class TelegramError(Exception):
    def __init__(self, code, description='', retry_after=0):
        super().__init__(f'Telegram API, код {code}')
        self.code = code
        self.description = description
        self.retry_after = retry_after


class Telegram:
    def __init__(self, token):
        self.base = f'https://api.telegram.org/bot{token}/'

    def call(self, method, **fields):
        request = Request(self.base + method, json.dumps(fields).encode(),
                          {'Content-Type': 'application/json'})
        code = 0
        try:
            try:
                with urlopen(request, timeout=16) as response:
                    result = json.load(response)
            except HTTPError as error:
                code = error.code
                with error:
                    result = json.load(error)
        except (URLError, OSError, ValueError) as error:
            raise TelegramError(code) from error
        if not result.get('ok'):
            raise TelegramError(result.get('error_code', code), result.get('description', ''),
                                result.get('parameters', {}).get('retry_after', 0))
        return result['result']

    def send(self, chat_id, text, **fields):
        return self.call('sendMessage', chat_id=chat_id, text=text,
                         link_preview_options={'is_disabled': True}, **fields)


def button(text, data):
    return {'text': text, 'callback_data': data}


def menu(storage, chat_id, page):
    prefs, since = storage.chat(chat_id)
    if page == 'main':
        status = 'включены' if since is not None else 'на паузе'
        toggle = button('⏸ Пауза', 'enable:0') if since is not None else button('▶️ Включить', 'enable:1')
        return (f'🔔 Steal an Egg\nУведомления {status}.\n\n'
                'Выберите редкости, локации и события. Для яиц должны совпасть и редкость, и локация.',
                [[button(TITLES['rarity'], 'menu:rarity'), button(TITLES['location'], 'menu:location')],
                 [button(TITLES['event'], 'menu:event')], [toggle]])

    options = {'rarity': RARITIES, 'event': EVENT_NAMES, 'location': storage.locations()}[page]
    selected = prefs[page]
    rows = []
    if page == 'location':
        rows.append([button(('✅ ' if selected is None else '▫️ ') + 'Все локации', 'set:location:all:1')])
    for key, name in options.items():
        checked = key in (selected or [])
        rows.append([button(('✅ ' if checked else '▫️ ') + name,
                            f'set:{page}:{key}:{int(not checked)}')])
    if page == 'location':
        choices = rows[1:]
        rows = rows[:1] + [choices[i] + (choices[i+1] if i+1 < len(choices) else [])
                           for i in range(0, len(choices), 2)]
    rows.append([button('← Назад', 'menu:main')])
    help_text = {'rarity': 'Можно выбрать несколько редкостей.',
                 'location': 'Выберите несколько локаций или «Все локации».',
                 'event': 'Включите события, о начале которых хотите узнать.'}
    return f'{TITLES[page]}\n\n{help_text[page]}', rows


class Bot:
    def __init__(self, telegram, storage, display_zone):
        self.telegram = telegram
        self.storage = storage
        self.display_zone = display_zone
        self.feed_ok = None
        self.feed_error = False
        self.send_after = 0

    def display_time(self, at):
        value = datetime.fromtimestamp(at, self.display_zone)
        return f'{value:%d.%m %H:%M:%S} {value.tzname()}'

    def alert_text(self, alert):
        if alert.scheduled:
            heading = '🗓 Идёт по расписанию' if time.time() >= alert.at + 15 else '🗓 Начало по расписанию'
        elif alert.event:
            heading = '🎉 Сообщение о начале события'
        else:
            heading = f'🥚 {RARITIES[alert.rarity]} · Сообщение о спавне'
        return (f'{heading}\n{alert.name}\n📍 {alert.place or "Локация не указана"}\n'
                f'🕒 {self.display_time(alert.at)}\n{LIVE_URL}')

    def show_menu(self, chat_id, page='main', message_id=None):
        text, rows = menu(self.storage, chat_id, page)
        markup = {'inline_keyboard': rows}
        if message_id is None:
            self.telegram.send(chat_id, text, reply_markup=markup)
            return
        try:
            self.telegram.call('editMessageText', chat_id=chat_id, message_id=message_id,
                               text=text, reply_markup=markup)
        except TelegramError as error:
            if 'message is not modified' not in error.description:
                raise

    def handle(self, update):
        callback = update.get('callback_query')
        if callback:
            message = callback.get('message', {})
            if message.get('chat', {}).get('type') != 'private':
                return
            chat_id = message['chat']['id']
            data = callback.get('data', '').split(':')
            page = 'main'
            if len(data) == 2 and data[0] == 'menu' and data[1] in (TITLES.keys() | {'main'}):
                page = data[1]
            elif len(data) == 4 and data[0] == 'set' and data[1] in TITLES and data[3] in ('0', '1'):
                _, page, key, enable = data
                self.storage.update_filter(chat_id, page, key, enable == '1')
            elif data in (['enable', '0'], ['enable', '1']):
                self.storage.set_enabled(chat_id, data[1] == '1')
            self.telegram.call('answerCallbackQuery', callback_query_id=callback['id'])
            self.show_menu(chat_id, page, message['message_id'])
            return

        message = update.get('message', {})
        if message.get('chat', {}).get('type') != 'private':
            return
        chat_id = message['chat']['id']
        command = message.get('text', '').partition(' ')[0].partition('@')[0]
        if command == '/start':
            self.storage.set_enabled(chat_id, True)
            self.show_menu(chat_id)
        elif command == '/filters':
            self.show_menu(chat_id)
        elif command == '/stop':
            self.storage.set_enabled(chat_id, False)
            self.show_menu(chat_id)
        elif command == '/test':
            self.telegram.send(chat_id, '✅ Тестовое сообщение доставлено. Фильтры открываются через /filters.')
        elif command == '/status':
            state = 'временно недоступна' if self.feed_error else 'ожидаю первую проверку'
            if self.feed_ok is not None:
                checked = self.display_time(self.feed_ok)
                state = f'{state}. Последняя успешная проверка {checked}' if self.feed_error else f'доступна. Проверено {checked}'
            now = int(time.time())
            eclipse = next(alert for alert in scheduled_alerts(now) if alert.event == 'eclipse')
            prefs, since = self.storage.chat(chat_id)
            filter_state = 'включены' if since is not None and matches(eclipse, prefs) else 'выключены'
            round_state = (f'Текущий раунд до {self.display_time(eclipse.expires)}.' if now < eclipse.expires
                           else f'Следующий раунд в {self.display_time(eclipse.at + 1800)}.')
            self.telegram.send(chat_id, f'Лента EggPing {state}.\n\n'
                               f'Cosmic Eclipse · уведомления {filter_state}.\n{round_state}')

    def deliver(self):
        if time.time() < self.send_after:
            return
        for chat_id, alert in self.storage.pending(int(time.time())):
            now = int(time.time())
            prefs, since = self.storage.chat(chat_id)
            if since is None or alert.expires <= now or not matches(alert, prefs):
                self.storage.finish(chat_id, alert.id)
                continue
            try:
                self.telegram.send(chat_id, self.alert_text(alert))
            except TelegramError as error:
                if error.code == 403:
                    self.storage.set_enabled(chat_id, False)
                elif error.code == 400:
                    self.storage.finish(chat_id, alert.id, record_scheduled=alert.scheduled)
                    LOG.warning('Telegram отклонил сообщение, код 400')
                else:
                    self.send_after = now + (error.retry_after or 15)
                    self.storage.finish(chat_id, alert.id, self.send_after)
                    LOG.warning('%s при отправке, повтор запланирован', error)
                    return
            else:
                self.storage.finish(chat_id, alert.id, record_scheduled=alert.scheduled)

    def run(self, interval):
        offset = 0
        next_feed = next_updates = 0
        feed_request = updates_request = None
        feed_backoff = interval
        with ThreadPoolExecutor(max_workers=2) as pool:
            while True:
                if updates_request is not None and updates_request.done():
                    try:
                        updates = updates_request.result()
                    except TelegramError as error:
                        if error.code in (401, 409):
                            raise
                        LOG.warning('%s при получении команд', error)
                        next_updates = time.monotonic() + (error.retry_after or 5)
                    else:
                        for update in updates:
                            try:
                                self.handle(update)
                            except TelegramError as error:
                                LOG.warning('%s при обработке команды', error)
                            offset = update['update_id'] + 1
                    updates_request = None

                if feed_request is not None and feed_request.done():
                    try:
                        alerts = feed_request.result()
                    except (OSError, ValueError) as error:
                        LOG.warning('Лента EggPing недоступна: %s', error)
                        self.feed_error = True
                        feed_backoff = max(interval, min(feed_backoff * 2, 60))
                        retry_after = error.headers.get('Retry-After', '') if isinstance(error, HTTPError) else ''
                        if retry_after.isdecimal():
                            feed_backoff = max(feed_backoff, int(retry_after))
                        next_feed = time.monotonic() + feed_backoff
                    else:
                        now = int(time.time())
                        self.storage.ingest(alerts, now)
                        self.feed_ok = now
                        self.feed_error = False
                        feed_backoff = interval
                    feed_request = None

                now = int(time.time())
                self.storage.ingest(scheduled_alerts(now), now)
                self.deliver()

                if feed_request is None and time.monotonic() >= next_feed:
                    feed_request = pool.submit(fetch_alerts)
                    next_feed = time.monotonic() + interval
                if updates_request is None and time.monotonic() >= next_updates:
                    updates_request = pool.submit(self.telegram.call, 'getUpdates', offset=offset, timeout=10,
                                                  allowed_updates=['message', 'callback_query'])
                pending = [request for request in (feed_request, updates_request) if request is not None]
                if pending:
                    wait(pending, timeout=1, return_when=FIRST_COMPLETED)
                else:
                    time.sleep(1)


def load_config():
    file = ROOT / '.env'
    if file.exists():
        for line in file.read_text(encoding='utf-8-sig').splitlines():
            key, sep, value = line.partition('=')
            if sep and key.strip() in ('TELEGRAM_BOT_TOKEN', 'EGGPING_POLL_SECONDS', 'DISPLAY_UTC_OFFSET'):
                os.environ.setdefault(key.strip(), value.strip().strip('"\''))


def main():
    parser = argparse.ArgumentParser(description='Telegram-уведомления о Steal an Egg')
    parser.add_argument('--check-feed', action='store_true', help='проверить EggPing без токена и базы')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    if args.check_feed:
        try:
            alerts = fetch_alerts()
        except (URLError, OSError, ValueError) as error:
            raise SystemExit(f'Не удалось прочитать {FEED_URL} — {error}') from None
        print(f'EggPing доступен. Яйца в ленте: {sum(not a.event for a in alerts)}. '
              f'Отметки случайных событий: {sum(bool(a.event) for a in alerts)}.')
        return

    load_config()
    token = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
    if not re.fullmatch(r'\d+:[A-Za-z0-9_-]+', token):
        raise SystemExit('Укажите токен @BotFather в TELEGRAM_BOT_TOKEN в файле .env.')
    try:
        interval = int(os.environ.get('EGGPING_POLL_SECONDS', DEFAULT_POLL_SECONDS))
        utc = os.environ.get('DISPLAY_UTC_OFFSET', '+07:00')
        if interval < 5 or not re.fullmatch(r'[+-]\d{2}:[0-5]\d', utc):
            raise ValueError
        minutes = (int(utc[1:3]) * 60 + int(utc[4:])) * (-1 if utc[0] == '-' else 1)
        zone = timezone(timedelta(minutes=minutes))
    except ValueError:
        raise SystemExit('Интервал должен быть не меньше 5 секунд, смещение UTC задаётся как +07:00.') from None
    telegram = Telegram(token)
    try:
        identity = telegram.call('getMe')
        telegram.call('setMyCommands', commands=[
            {'command': 'start', 'description': 'Включить уведомления'},
            {'command': 'filters', 'description': 'Настроить фильтры'},
            {'command': 'stop', 'description': 'Приостановить уведомления'},
            {'command': 'status', 'description': 'Проверить источник'},
            {'command': 'test', 'description': 'Получить тестовое сообщение'},
        ])
        LOG.info('Бот @%s запущен', identity['username'])
        Bot(telegram, Storage(ROOT / 'bot.sqlite3'), zone).run(interval)
    except TelegramError as error:
        message = {401: 'Telegram отклонил токен.', 409: 'Telegram обнаружил другой запущенный экземпляр или вебхук.'}
        raise SystemExit(message.get(error.code, f'Не удалось подключиться к Telegram ({error.code}).')) from None
    except KeyboardInterrupt:
        LOG.info('Бот остановлен')


if __name__ == '__main__':
    main()
