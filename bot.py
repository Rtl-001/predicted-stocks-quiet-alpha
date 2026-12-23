"""Quiet Alpha: standard-library-only, opt-in paper trading executor."""
import argparse
from contextlib import contextmanager
from datetime import datetime, time as dt_time, timezone
from decimal import Decimal, ROUND_DOWN
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

D = Decimal
ET = ZoneInfo('America/New_York')
TERMINAL = {'filled', 'cancelled', 'rejected', 'expired'}
SYMBOLS = {'SPY', 'QQQ', 'XLV', 'XLP', 'IEF'}


def utcnow():
    return datetime.now(timezone.utc)


def decimal_text(value):
    return format(D(value).quantize(D('0.00000001'), rounding=ROUND_DOWN), 'f')


def atomic_json(path, value):
    path = Path(path).expanduser()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.' + path.name)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(value, f, indent=2, sort_keys=True)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        # Ensure the rename, including its counter allocation, survives a reboot.
        dfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class APIError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__('API HTTP ' + str(code))


class API:
    def __init__(self, base, key):
        if base != 'https://api.predicted.gg':
            raise ValueError('Unexpected API host')
        self.base, self.key = base, key

    def request(self, method, path, body=None):
        headers = {'Authorization': 'Bearer ' + self.key,
                   'Content-Type': 'application/json', 'User-Agent': 'QuietAlpha/1.0'}
        raw = None if body is None else json.dumps(body, sort_keys=True).encode()
        request = urllib.request.Request(self.base + path, data=raw,
                                         headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as e:
            # Do not log response bodies, headers, or exception request objects.
            raise APIError(e.code) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise APIError('transport') from None


class Bot:
    def __init__(self, config, api=None, sleep=time.sleep, now=utcnow):
        self.c, self.sleep, self.now = config, sleep, now
        self.path = Path(config['state_file']).expanduser()
        self.api = api
        self.s = {'next_n': 1, 'orders': {}, 'actions': {}, 'triggered': [],
                  'high': config['initial_equity'], 'days': {}, 'halt_add': False}

    @contextmanager
    def locked(self):
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        lockpath = self.path.with_suffix('.lock')
        fd = os.open(lockpath, os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if self.path.exists():
                self.s = json.loads(self.path.read_text())
            yield self

    def save(self):
        atomic_json(self.path, self.s)

    def guard(self, live):
        if not live or not os.environ.get('PREDICTED_API_KEY'):
            raise RuntimeError('Live requires --live and PREDICTED_API_KEY')
        if not Path(self.c['enabled_file']).expanduser().is_file():
            raise RuntimeError('Live disabled: ENABLED file missing')
        if not re.fullmatch('[0-9a-f]{8}', self.c['commit8']) or self.c['commit8'] == '00000000':
            raise RuntimeError('Live disabled: commit8 is not finalized')

    def session(self):
        now = self.now().astimezone(ET)
        day = now.date().isoformat()
        close = dt_time(13) if day == '2026-12-24' else dt_time(16)
        if day not in self.c['trading_days'] or not dt_time(9, 30) <= now.time() < close:
            raise RuntimeError('Outside configured regular market session')
        return now

    def allocate(self, action, symbol, side, amount, field):
        if action not in self.s['orders']:
            n = self.s['next_n']
            body = {'client_order_id': 'mf1.%s.%d' % (self.c['commit8'], n),
                    'symbol': symbol, 'asset_class': 'stock', 'side': side,
                    'type': 'market', 'time_in_force': 'day', field: decimal_text(amount)}
            self.s['next_n'] = n + 1
            self.s['orders'][action] = {'body': body}
            self.save()  # Persist the exact body BEFORE the first network request.
        return self.s['orders'][action]

    def submit(self, action, symbol, side, amount, field):
        """Resume an exact persisted request; terminal refusal is also durable."""
        record = self.allocate(action, symbol, side, amount, field)
        if record.get('terminal'):
            return record['terminal']
        self.guard(True)
        self.session()
        if record.get('uncertain') and 'id' not in record:
            query = urllib.parse.urlencode({'client_order_id': record['body']['client_order_id']})
            found = self.api.request('GET', '/v1/orders?' + query)['items']
            if found:
                record['id'] = found[0]['id']
                self.save()
        if 'id' not in record:
            # A lost HTTP response must replay this same body, never a new id.
            for attempt in range(3):
                try:
                    self.guard(True)
                    moment = self.session()
                    if side == 'buy' and moment.time() >= dt_time(11):
                        raise RuntimeError('Buy deadline reached')
                    if side == 'sell' and not record.get('uncertain'):
                        held = sum((D(p['qty']) for p in self.positions()
                                    if p['symbol'] == symbol), D(0))
                        if D(record['body']['qty']) > held:
                            raise RuntimeError('Sell intent exceeds current long position')
                    record['uncertain'] = True
                    self.save()
                    result = self.api.request('POST', '/v1/orders', record['body'])
                    record['id'] = result['order']['id']
                    self.save()
                    break
                except APIError as exc:
                    if exc.code == 422:
                        record['terminal'] = {'status': 'rejected', 'filled_qty': '0'}
                        self.save()
                        return record['terminal']
                    if exc.code not in {'transport', 429, 500, 502, 503, 504} or attempt == 2:
                        raise
                    self.sleep(self.c['retry_seconds'])
        # Only a final status permits a smaller replacement order. A working
        # partially_filled order can still fill: never race it with a new order.
        self.sleep(self.c['confirm_seconds'])
        order = self.api.request('GET', '/v1/orders/' + record['id'])
        record['last'] = order
        if order['status'] in TERMINAL:
            record['terminal'] = order
        self.save()
        if order['status'] not in TERMINAL:
            raise RuntimeError('Order is still working; rerun same action to reconcile')
        logging.info('Order %s %s filled_qty=%s', record['body']['client_order_id'],
                     order['status'], order.get('filled_qty', '0'))
        return order

    def execute(self, action, symbol, side, amount, field):
        if self.s['actions'].get(action, {}).get('done'):
            return
        if symbol not in SYMBOLS or side not in {'buy', 'sell'} or D(amount) <= 0:
            raise ValueError('Invalid order intent')
        # Snapshot the target once. A restart cannot recompute a smaller target
        # from a position already partly reduced by the previous process.
        intent = self.s['actions'].setdefault(action, {
            'symbol': symbol, 'side': side, 'amount': str(amount), 'field': field})
        self.save()
        remaining = D(intent['amount'])
        for index in range(self.c['max_extra_attempts'] + 1):
            key = action + '/' + str(index)
            size = remaining if index == 0 else remaining / 2
            if size < D('0.00000001'):
                break
            if index:
                self.sleep(self.c['retry_seconds'])
            result = self.submit(key, symbol, side, size, field)
            body = self.s['orders'][key]['body']
            filled = D(result.get('filled_qty', '0'))
            if field == 'notional':
                if filled and not result.get('avg_fill_price'):
                    raise RuntimeError('Missing fill price; cannot safely size remainder')
                consumed = filled * D(result.get('avg_fill_price', '0'))
            else:
                consumed = filled
            remaining = max(D(0), remaining - consumed)
            # A fully filled notional order can leave rounding cents only.
            if result['status'] == 'filled' and index == 0:
                remaining = D(0)
            if remaining <= (D('0.01') if field == 'notional' else D('0.00000001')):
                break
        intent['done'] = True
        intent['remaining'] = str(remaining)
        self.save()
        if remaining > 0:
            logging.warning('Action %s exhausted bounded attempts; remainder=%s %s',
                            action, remaining, field)

    def positions(self):
        items = self.api.request('GET', '/v1/positions')['items']
        for p in items:
            if p['asset_class'] != 'stock' or p['symbol'] not in SYMBOLS or D(p['qty']) < 0:
                raise RuntimeError('Unexpected position; refusing automatic execution')
        return [p for p in items if D(p['qty']) > 0]

    def curve(self):
        return self.api.request('GET', '/v1/agents/' + self.c['handle'] + '/equity?window=all')['points']

    def snapshot(self):
        account = self.api.request('GET', '/v1/account')
        equity = D(account['equity'])
        if equity <= 0:
            raise RuntimeError('Invalid account equity')
        now = self.now().astimezone(ET)
        day = now.date().isoformat()
        # Fetch once on a new day, using the last mark no later than the prior
        # session close. This includes overnight moves in the next day's loss.
        points = None
        if day not in self.s['days'] or (day >= '2026-12-24' and 'dec23_return' not in self.s):
            points = self.curve()
            dated = sorted((datetime.fromisoformat(p['time'].replace('Z', '+00:00')).astimezone(ET),
                            D(p['equity'])) for p in points)
            self.s['high'] = str(max([D(self.s['high']), equity] + [v for t, v in dated]))
            if day not in self.s['days']:
                if day == '2026-12-23':
                    anchor = D(self.c['initial_equity'])
                else:
                    prior = [d for d in self.c['trading_days'] if d < day]
                    if not prior:
                        raise RuntimeError('Missing previous session')
                    previous = prior[-1]
                    close = dt_time(13) if previous == '2026-12-24' else dt_time(16)
                    eligible = [(t, v) for t, v in dated
                                if t.date().isoformat() == previous and t.time() <= close]
                    if not eligible:
                        raise RuntimeError('Previous close equity unavailable')
                    stamp, anchor = eligible[-1]
                    close_dt = datetime.combine(stamp.date(), close, tzinfo=ET)
                    if (close_dt - stamp).total_seconds() > 600:
                        raise RuntimeError('Previous close equity is stale')
                self.s['days'][day] = {'anchor': str(anchor)}
            if day >= '2026-12-24' and 'dec23_return' not in self.s:
                closing = [(t, v) for t, v in dated
                           if t.date().isoformat() == '2026-12-23' and t.time() <= dt_time(16)]
                if not closing or (datetime.combine(closing[-1][0].date(), dt_time(16), tzinfo=ET)
                                   - closing[-1][0]).total_seconds() > 600:
                    raise RuntimeError('December 23 close unavailable')
                self.s['dec23_return'] = str(closing[-1][1] / D(self.c['initial_equity']) - 1)
        self.s['high'] = str(max(D(self.s['high']), equity))
        self.s['last_equity'] = str(equity)
        self.s['last_as_of'] = account['as_of']
        self.save()
        return equity, D(self.s['days'][day]['anchor'])

    def risk_decision(self, equity, anchor):
        """Latch every reached tier; return one strictest new reduction."""
        risk = {k: D(v) for k, v in self.c['risk'].items()}
        high = max(D(self.s['high']), equity)
        self.s['high'] = str(high)
        daily, total, dd = equity / anchor - 1, equity / D(self.c['initial_equity']) - 1, equity / high - 1
        if high / D(self.c['initial_equity']) - 1 >= risk['profit_half']:
            self.s['profit_armed'] = True
        hits = []
        for name, value, threshold, mode, target in [
            ('daily_stop_add', daily, risk['daily_stop_add'], 'none', '1'),
            ('daily_half', daily, risk['daily_half'], 'half', '0.20'),
            ('daily_ten', daily, risk['daily_ten'], 'cap', '0.10'),
            ('daily_flat', daily, risk['daily_flat'], 'cap', '0'),
            ('drawdown_ten', dd, risk['drawdown_ten'], 'cap', '0.10'),
            ('drawdown_flat', dd, risk['drawdown_flat'], 'cap', '0'),
            ('profit_half', -total, -risk['profit_half'], 'half', '0.20'),
            ('profit_flat', -total, -risk['profit_flat'], 'cap', '0'),
            ('profit_trail', dd if self.s.get('profit_armed') else D(0), risk['profit_trail'], 'cap', '0'),
        ]:
            tag = name
            if value <= threshold:
                self.s['halt_add'] = True
                if tag not in self.s['triggered']:
                    hits.append({'tag': tag, 'mode': mode, 'cap': target})
        # Resume a persisted risk plan before evaluating a new plan.
        return hits

    def risk_check(self):
        # Complete unfinished plans first: latched flags alone must never hide
        # an interrupted reduction. Quantities are immutable across restarts.
        for key, plan in list(self.s.get('risk_plans', {}).items()):
            if not plan.get('done'):
                self.reduce_plan(key, plan)
        equity, anchor = self.snapshot()
        hits = self.risk_decision(equity, anchor)
        if not hits:
            self.save()
            return
        positions = self.positions()
        gross = sum((D(p['qty']) * D(p.get('mark_price', p['avg_cost'])) for p in positions), D(0))
        factor = D(1)
        for hit in hits:
            if hit['mode'] != 'none':
                if hit['mode'] == 'half':
                    factor = min(factor, D('0.5'))
                else:
                    capfactor = min(D(1), equity * D(hit['cap']) / gross) if gross else D(0)
                    factor = min(factor, capfactor)
        tags = sorted(h['tag'] for h in hits)
        key = 'risk/' + '|'.join(tags)
        plan = {'orders': [{'symbol': p['symbol'], 'qty': decimal_text(D(p['qty']) * (1 - factor))}
                           for p in positions if factor < 1]}
        self.s.setdefault('risk_plans', {})[key] = plan
        self.s['triggered'].extend(tags)
        self.save()
        self.reduce_plan(key, plan)

    def reduce_plan(self, key, plan):
        for p in plan['orders']:
            if D(p['qty']) > 0:
                self.execute(key + '/' + p['symbol'], p['symbol'], 'sell', p['qty'], 'qty')
        # Bounded split retries may leave residual exposure. Keep the plan
        # visible as exhausted instead of pretending its objective was reached.
        plan['done'] = True
        plan['exhausted'] = any(D(self.s['actions'].get(key + '/' + p['symbol'], {}).get('remaining', '0')) > 0
                                for p in plan['orders'])
        if plan['exhausted']:
            logging.error('Risk plan exhausted; residual exposure needs review')
        self.save()

    def tranche(self, command):
        now = self.session()
        expected = '2026-12-23' if command == 'tranche1' else '2026-12-24'
        start = dt_time(10, 15) if command == 'tranche1' else dt_time(10, 10)
        if now.date().isoformat() != expected or not start <= now.time() < dt_time(11):
            raise RuntimeError('Outside tranche execution window')
        # Enforce risk rules before adding any exposure.
        self.risk_check()
        if self.s['halt_add']:
            logging.info('Tranche skipped: additions permanently halted')
            return
        last_start = None
        for index, (symbol, amount) in enumerate(self.c[command].items()):
            if last_start is not None:
                self.sleep(max(0, self.c['interval_seconds'] - (self.now() - last_start).total_seconds()))
            last_start = self.now()
            now = self.session()
            if now.time() >= dt_time(11):
                raise RuntimeError('Tranche deadline reached')
            if (command == 'tranche2' and symbol != 'IEF' and
                    D(self.s['dec23_return']) <= D(self.c['risk']['cancel_second_stocks'])):
                logging.info('Second stock tranche cancelled after December 23 loss')
                continue
            account = self.api.request('GET', '/v1/account')
            # Cash-funded only; never rely on margin buying power.
            if D(account['cash']) < D(amount):
                raise RuntimeError('Insufficient settled paper cash')
            self.execute(command + '/' + symbol, symbol, 'buy', amount, 'notional')

    def final_sell(self):
        now = self.session()
        if now.date().isoformat() != '2026-12-30' or now.time() < dt_time(15, 15):
            raise RuntimeError('Outside final liquidation window')
        self.s['halt_add'] = True
        self.save()
        last_start = None
        for index, symbol in enumerate(self.c['final_order']):
            if last_start is not None:
                self.sleep(max(0, self.c['interval_seconds'] - (self.now() - last_start).total_seconds()))
            last_start = self.now()
            match = next((p for p in self.positions() if p['symbol'] == symbol), None)
            if match:
                self.execute('final/' + symbol, symbol, 'sell', match['qty'], 'qty')
        # Absolute time, so confirmations and retries do not push the check
        # 20 minutes after completion of the initial sell sequence.
        target = self.now().astimezone(ET).replace(hour=15, minute=35, second=0, microsecond=0)
        self.sleep(max(0, (target - self.now().astimezone(ET)).total_seconds()))
        for p in self.positions():
            self.execute('final/residual/' + p['symbol'], p['symbol'], 'sell', p['qty'], 'qty')
        residual = self.positions()
        self.s['final_flat'] = not residual
        self.save()
        if residual:
            raise RuntimeError('Final liquidation incomplete; residual positions remain')

    def run(self, command):
        if command == 'status':
            account = self.api.request('GET', '/v1/account')
            print(json.dumps({'equity': account['equity'], 'cash': account['cash'],
                              'positions': self.positions(), 'next_n': self.s['next_n']}))
        else:
            self.session()
            if command.startswith('tranche'):
                self.tranche(command)
            elif command == 'risk-check':
                self.risk_check()
            elif command == 'final-sell':
                self.final_sell()

    def plan(self, command):
        return {'command': command, 'mode': 'dry-run',
                'tranche1': self.c['tranche1'], 'tranche2': self.c['tranche2'],
                'risk': self.c['risk'], 'final_order': self.c['final_order'],
                'interval_seconds': self.c['interval_seconds'],
                'commit8': self.c['commit8'], 'live_enabled': False}


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', nargs='?', default='dry-run',
                        choices=['tranche1', 'tranche2', 'risk-check', 'final-sell', 'status', 'dry-run'])
    parser.add_argument('--config', default=str(Path(__file__).with_name('strategy.json')))
    parser.add_argument('--live', action='store_true')
    return parser.parse_args()


def main():
    args = parse_args()
    config = json.loads(Path(args.config).read_text())
    bot = Bot(config)
    if not args.live or args.command == 'dry-run':
        print(json.dumps(bot.plan(args.command), indent=2))
        return 0
    try:
        log = Path(config['log_file']).expanduser()
        log.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        fd = os.open(log, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        os.close(fd)
        logging.basicConfig(filename=log, level=logging.INFO,
                            format='%(asctime)s %(levelname)s %(message)s')
        bot.guard(args.live)
        bot.api = API(config['api_base'], os.environ['PREDICTED_API_KEY'])
        with bot.locked():
            bot.run(args.command)
        return 0
    except (RuntimeError, ValueError, KeyError, OSError) as exc:
        reason = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        logging.error('Command %s failed: %s', args.command, reason)
        print('Command refused or incomplete; inspect configuration/state and protected log.')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
