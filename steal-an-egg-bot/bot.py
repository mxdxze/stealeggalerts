import argparse
import json
import logging
import os
import re
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from feed import EVENT_NAMES, FEED_URL, RARITIES, egg_biome, fetch_alerts, scheduled_alerts
from storage import Storage, matches

ROOT = Path(__file__).resolve().parent
FILTER_GROUPS = {'rarity': 'eggs', 'location': 'eggs', 'event': 'event'}
LOG = logging.getLogger('egg_bot')
DEFAULT_POLL_SECONDS = 2
EVENT_POLL_SECONDS = 15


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


def filter_buttons(group, options, selected):
    return [button(('✅ ' if key in selected else '▫️ ') + name,
                   f'set:{group}:{key}:{int(key not in selected)}') for key, name in options.items()]


def menu(storage, chat_id, page):
    prefs, since = storage.chat(chat_id)
    if page == 'main':
        status = 'включены' if since is not None else 'на паузе'
        toggle = button('⏸ Пауза', 'enable:0') if since is not None else button('▶️ Включить', 'enable:1')
        return (f'🔔 Steal an Egg\nУведомления {status}.\n\n'
                'Выберите редкости, локации и события. Для яиц должны совпасть и редкость, и локация.',
                [[button('🥚 Фильтры яиц', 'menu:eggs')],
                 [button('Игровые события', 'menu:event')], [toggle]])

    if page == 'eggs':
        selected = prefs['location']
        all_label = ('✅ ' if selected is None else '▫️ ') + 'Все локации'
        choices = filter_buttons('location', storage.locations(), selected or [])
        rows = [filter_buttons('rarity', RARITIES, prefs['rarity']),
                [button(all_label, 'set:location:all:1')]]
        rows.extend(choices[i:i + 2] for i in range(0, len(choices), 2))
        text = '🥚 Фильтры яиц\n\n' \
               'Выберите редкости в первой строке и локации ниже. Оба фильтра действуют вместе.'
    else:
        rows = [[choice] for choice in filter_buttons('event', EVENT_NAMES, prefs['event'])]
        text = 'Игровые события\n\nВключите события, о начале которых хотите узнать.'
    rows.append([button('← Назад', 'menu:main')])
    return text, rows


class Bot:
    def __init__(self, telegram, storage, display_zone):
        self.telegram = telegram
        self.storage = storage
        self.display_zone = display_zone
        self.feed_ok = {}
        self.feed_errors = set()
        self.send_after = 0

    def display_time(self, at):
        value = datetime.fromtimestamp(at, self.display_zone)
        return f'{value:%d.%m %H:%M:%S} {value.tzname()}'

    def alert_text(self, alert):
        fields = [('ℹ️', 'Название', alert.name)]
        if alert.event:
            heading = 'Событие уже идёт!' if alert.scheduled and time.time() >= alert.at + 15 else 'Началось новое событие!'
            fields.append(('🏝', 'Биом', alert.place or 'Не указан'))
        else:
            rarity = RARITIES[alert.rarity]
            heading = f'Заспавнилось {rarity} яйцо!'
            biome = next((name for place in alert.locations if (name := egg_biome(place))),
                         alert.place or 'Не указан')
            fields.extend([('✨', 'Редкость', rarity), ('🏝', 'Биом', biome)])
        details = '\n'.join(f'{icon} | <b>{label}: {escape(value, quote=False)}</b>'
                            for icon, label, value in fields)
        note = '\n<i>По расписанию</i>' if alert.scheduled else ''
        return f'🚨 <b>{heading}</b>\n\n<blockquote>{details}</blockquote>{note}'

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
            if len(data) == 2 and data[0] == 'menu' and data[1] in (FILTER_GROUPS.keys() | {'main', 'eggs'}):
                page = FILTER_GROUPS.get(data[1], data[1])
            elif len(data) == 4 and data[0] == 'set' and data[1] in FILTER_GROUPS and data[3] in ('0', '1'):
                _, group, key, enable = data
                self.storage.update_filter(chat_id, group, key, enable == '1')
                page = FILTER_GROUPS[group]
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
            statuses = []
            for section, label in (('eggs', 'Яйца'), ('events', 'События')):
                state = 'временно недоступны' if section in self.feed_errors else 'ожидаю первую проверку'
                if section in self.feed_ok:
                    checked = self.display_time(self.feed_ok[section])
                    state = (f'{state}. Последний ответ {checked}' if section in self.feed_errors
                             else f'доступны. Проверено {checked}')
                statuses.append(f'{label} · {state}')
            now = int(time.time())
            eclipse = next(alert for alert in scheduled_alerts(now) if alert.event == 'eclipse')
            prefs, since = self.storage.chat(chat_id)
            filter_state = 'включены' if since is not None and matches(eclipse, prefs) else 'выключены'
            round_state = (f'Текущий раунд до {self.display_time(eclipse.expires)}.' if now < eclipse.expires
                           else f'Следующий раунд в {self.display_time(eclipse.at + 1800)}.')
            source_status = '\n'.join(statuses)
            self.telegram.send(chat_id, f'Pluvarion\n{source_status}\n\n'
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
                self.telegram.send(chat_id, self.alert_text(alert), parse_mode='HTML')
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
        next_updates = 0
        updates_request = None
        intervals = {'eggs': interval, 'events': EVENT_POLL_SECONDS}
        next_feed = dict.fromkeys(intervals, 0)
        feed_requests = dict.fromkeys(intervals)
        feed_backoff = intervals.copy()
        with ThreadPoolExecutor(max_workers=3) as pool:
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

                for section, request in feed_requests.items():
                    if request is None or not request.done():
                        continue
                    try:
                        alerts = request.result()
                    except (OSError, ValueError) as error:
                        LOG.warning('Лента Pluvarion (%s) недоступна: %s', section, error)
                        self.feed_errors.add(section)
                        delay = max(intervals[section], min(feed_backoff[section] * 2, 60))
                        retry_after = error.headers.get('Retry-After', '') if isinstance(error, HTTPError) else ''
                        if retry_after.isdecimal():
                            delay = max(delay, int(retry_after))
                        feed_backoff[section] = delay
                        next_feed[section] = time.monotonic() + delay
                    else:
                        now = int(time.time())
                        self.storage.ingest(alerts, now)
                        self.feed_ok[section] = now
                        self.feed_errors.discard(section)
                        feed_backoff[section] = intervals[section]
                    feed_requests[section] = None

                now = int(time.time())
                self.storage.ingest(scheduled_alerts(now), now)
                self.deliver()

                for section, request in feed_requests.items():
                    if request is None and time.monotonic() >= next_feed[section]:
                        feed_requests[section] = pool.submit(fetch_alerts, section)
                        next_feed[section] = time.monotonic() + intervals[section]
                if updates_request is None and time.monotonic() >= next_updates:
                    updates_request = pool.submit(self.telegram.call, 'getUpdates', offset=offset, timeout=10,
                                                  allowed_updates=['message', 'callback_query'])
                pending = [request for request in (*feed_requests.values(), updates_request) if request is not None]
                timeout = min([1, *(max(0, next_feed[section] - time.monotonic())
                                    for section, request in feed_requests.items() if request is None)])
                if pending:
                    wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
                else:
                    time.sleep(timeout)


def load_config():
    file = ROOT / '.env'
    if file.exists():
        for line in file.read_text(encoding='utf-8-sig').splitlines():
            key, sep, value = line.partition('=')
            if sep and key.strip() in ('TELEGRAM_BOT_TOKEN', 'PLUVARION_POLL_SECONDS', 'DISPLAY_UTC_OFFSET'):
                os.environ.setdefault(key.strip(), value.strip().strip('"\''))


def main():
    parser = argparse.ArgumentParser(description='Telegram-уведомления о Steal an Egg')
    parser.add_argument('--check-feed', action='store_true', help='проверить Pluvarion без токена и базы')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    if args.check_feed:
        try:
            eggs = fetch_alerts('eggs')
            events = fetch_alerts('events')
        except (URLError, OSError, ValueError) as error:
            raise SystemExit(f'Не удалось прочитать {FEED_URL} — {error}') from None
        print(f'Pluvarion доступен. Яйца в текущем блоке: {len(eggs)}. '
              f'Активные случайные события: {len(events)}.')
        return

    load_config()
    token = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
    if not re.fullmatch(r'\d+:[A-Za-z0-9_-]+', token):
        raise SystemExit('Укажите токен @BotFather в TELEGRAM_BOT_TOKEN в файле .env.')
    try:
        interval = int(os.environ.get('PLUVARION_POLL_SECONDS', DEFAULT_POLL_SECONDS))
        utc = os.environ.get('DISPLAY_UTC_OFFSET', '+07:00')
        if interval < 2 or not re.fullmatch(r'[+-]\d{2}:[0-5]\d', utc):
            raise ValueError
        minutes = (int(utc[1:3]) * 60 + int(utc[4:])) * (-1 if utc[0] == '-' else 1)
        zone = timezone(timedelta(minutes=minutes))
    except ValueError:
        raise SystemExit('Интервал должен быть не меньше 2 секунд, смещение UTC задаётся как +07:00.') from None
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
