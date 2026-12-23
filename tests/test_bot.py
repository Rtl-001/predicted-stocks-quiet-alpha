import copy
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bot import APIError, Bot, D, atomic_json


class Clock:
    def __init__(self, stamp='2026-12-23T15:15:00+00:00'):
        self.value = datetime.fromisoformat(stamp)
        self.waits = []

    def now(self):
        return self.value

    def sleep(self, seconds):
        self.waits.append(seconds)
        self.value += timedelta(seconds=seconds)


class FakeAPI:
    def __init__(self):
        self.posts, self.reads = [], []
        self.failures, self.results = [], []
        self.current = {}
        self.position_items = []
        self.points = []
        self.equity = '100000'
        self.on_post = None

    def request(self, method, path, body=None):
        self.reads.append((method, path))
        if method == 'POST':
            self.posts.append(copy.deepcopy(body))
            if self.failures:
                code = self.failures.pop(0)
                if code:
                    raise APIError(code)
            result = self.results.pop(0) if self.results else {'status': 'filled', 'filled_qty': body.get('qty', '10'), 'avg_fill_price': str(D(body.get('notional', '100')) / 10)}
            self.current = dict(result, id='o' + str(len(self.posts)))
            if self.on_post:
                self.on_post(body)
            return {'order': self.current}
        if path.startswith('/v1/orders?'):
            return {'items': []}
        if path.startswith('/v1/orders/'):
            return copy.deepcopy(self.current)
        if path == '/v1/account':
            return {'equity': self.equity, 'cash': '100000', 'as_of': '2026-12-23T15:15:00Z'}
        if path == '/v1/positions':
            return {'items': copy.deepcopy(self.position_items)}
        if '/equity?' in path:
            return {'points': self.points}
        raise AssertionError((method, path))


class BotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.c = json.loads((ROOT / 'strategy.json').read_text())
        self.c.update(state_file=self.tmp.name + '/state.json',
                      enabled_file=self.tmp.name + '/ENABLED', commit8='abcdef12')
        self.c.update(confirm_seconds=0, retry_seconds=0, interval_seconds=0)
        Path(self.c['enabled_file']).touch()
        self.env = patch.dict(os.environ, {'PREDICTED_API_KEY': 'test-not-a-real-key'})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.clock, self.api = Clock(), FakeAPI()
        self.b = Bot(self.c, self.api, self.clock.sleep, self.clock.now)

    def pos(self, symbol='SPY', qty='400', price='100'):
        return {'symbol': symbol, 'asset_class': 'stock', 'qty': qty,
                'avg_cost': price, 'mark_price': price}

    def test_tranche_amounts_and_five_symbols(self):
        self.assertEqual(self.c['tranche1'], dict(SPY='9000', QQQ='4800', XLV='3000', XLP='3000', IEF='4200'))
        self.assertEqual(self.c['tranche2'], dict(SPY='6000', QQQ='3200', XLV='2000', XLP='2000', IEF='2800'))
        self.assertEqual(sum(map(D, self.c['tranche1'].values())), 24000)
        self.assertEqual(sum(map(D, self.c['tranche2'].values())), 16000)

    def test_default_is_offline_and_no_state(self):
        result = subprocess.run([sys.executable, str(ROOT / 'bot.py')], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)['mode'], 'dry-run')
        self.assertFalse(Path(self.c['state_file']).exists())

    def test_guard_requires_enabled(self):
        Path(self.c['enabled_file']).unlink()
        with self.assertRaisesRegex(RuntimeError, 'ENABLED'):
            self.b.guard(True)
        with self.assertRaises(RuntimeError):
            self.b.submit('a', 'SPY', 'buy', '100', 'notional')
        self.assertFalse(self.api.posts)

    def test_guard_requires_flag_key_and_final_commit(self):
        with self.assertRaises(RuntimeError):
            self.b.guard(False)
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(RuntimeError):
                self.b.guard(True)
        self.c['commit8'] = '00000000'
        with self.assertRaises(RuntimeError):
            self.b.guard(True)

    def test_ids_counter_body_persisted_and_restart(self):
        one = self.b.allocate('a', 'SPY', 'buy', '100', 'notional')
        self.assertRegex(one['body']['client_order_id'], r'^mf1\.[0-9a-f]{8}\.[1-9][0-9]*$')
        self.assertEqual(one, self.b.allocate('a', 'SPY', 'buy', '999', 'notional'))
        other = Bot(self.c)
        with other.locked():
            two = other.allocate('b', 'IEF', 'buy', '50', 'notional')
            self.assertEqual(two['body']['client_order_id'], 'mf1.abcdef12.2')
        self.assertEqual(Path(self.c['state_file']).stat().st_mode & 0o777, 0o600)

    def test_transport_replays_identical_id_body(self):
        self.api.failures = ['transport', None]
        self.b.execute('a', 'SPY', 'buy', '100', 'notional')
        self.assertEqual(len(self.api.posts), 2)
        self.assertEqual(self.api.posts[0], self.api.posts[1])
        self.b.execute('a', 'SPY', 'buy', '100', 'notional')
        self.assertEqual(len(self.api.posts), 2)
        self.assertEqual(self.b.s['next_n'], 2)

    def test_crash_after_acceptance_reconciles_exact_id(self):
        rec = self.b.allocate('a/0', 'SPY', 'buy', '100', 'notional')
        rec['uncertain'] = True
        self.b.save()
        original = self.api.request
        self.api.current = {'id': 'recovered', 'status': 'filled', 'filled_qty': '1', 'avg_fill_price': '100'}
        def request(method, path, body=None):
            if path.startswith('/v1/orders?'):
                self.assertIn('mf1.abcdef12.1', path)
                return {'items': [self.api.current]}
            return original(method, path, body)
        self.api.request = request
        self.b.execute('a', 'SPY', 'buy', '100', 'notional')
        self.assertFalse(self.api.posts)

    def test_partial_terminal_retries_half_remaining_twice(self):
        self.api.results = [
            {'status': 'cancelled', 'filled_qty': '4', 'avg_fill_price': '10'},
            {'status': 'filled', 'filled_qty': '3', 'avg_fill_price': '10'},
            {'status': 'filled', 'filled_qty': '1.5', 'avg_fill_price': '10'}]
        self.b.execute('p', 'SPY', 'buy', '100', 'notional')
        self.assertEqual([D(x['notional']) for x in self.api.posts], [100, 30, 15])
        self.assertEqual(D(self.b.s['actions']['p']['remaining']), 15)
        self.assertEqual(len({x['client_order_id'] for x in self.api.posts}), 3)

    def test_refused_order_422_is_bounded(self):
        self.api.failures = [422, 422, 422]
        self.b.execute('r', 'SPY', 'buy', '100', 'notional')
        self.assertEqual([D(x['notional']) for x in self.api.posts], [100, 50, 50])
        # Both retries use half of the STILL-unfilled amount.
        self.assertEqual(self.b.s['next_n'], 4)

    def test_working_partial_never_spawns_replacement(self):
        self.api.position_items = [self.pos(qty='10')]
        self.api.results = [{'status': 'partially_filled', 'filled_qty': '2'}]
        with self.assertRaisesRegex(RuntimeError, 'still working'):
            self.b.execute('w', 'SPY', 'sell', '10', 'qty')
        self.assertEqual(len(self.api.posts), 1)
        self.api.current.update(status='filled', filled_qty='10')
        self.b.execute('w', 'SPY', 'sell', '10', 'qty')
        self.assertEqual(len(self.api.posts), 1)

    def test_every_daily_threshold_boundary(self):
        expected = {99800: 'daily_stop_add', 99650: 'daily_half', 99450: 'daily_ten', 99250: 'daily_flat'}
        for equity, name in expected.items():
            with self.subTest(name=name):
                self.b.s['triggered'] = []
                hits = self.b.risk_decision(D(equity), D(100000))
                self.assertTrue(any(h['tag'] == name for h in hits))
                self.assertTrue(self.b.s['halt_add'])

    def test_daily_tier_never_repeats_on_later_day(self):
        hits = self.b.risk_decision(D(99650), D(100000))
        self.b.s['triggered'].extend(h['tag'] for h in hits)
        self.clock.value = datetime.fromisoformat('2026-12-24T15:30:00+00:00')
        hits = self.b.risk_decision(D(99650), D(100000))
        self.assertFalse(any(h['tag'].startswith('daily_') for h in hits))

    def test_drawdown_thresholds(self):
        for equity, name in [(99350, 'drawdown_ten'), (99100, 'drawdown_flat')]:
            with self.subTest(name=name):
                hits = self.b.risk_decision(D(equity), D(equity))
                self.assertIn(name, [h['tag'] for h in hits])

    def test_profit_thresholds_and_trailing(self):
        self.assertIn('profit_half', [h['tag'] for h in self.b.risk_decision(D(100600), D(100600))])
        self.assertTrue(self.b.s['profit_armed'])
        hits = self.b.risk_decision(D('100348.50'), D('100348.50'))
        self.assertIn('profit_trail', [h['tag'] for h in hits])
        self.assertIn('profit_flat', [h['tag'] for h in self.b.risk_decision(D(101000), D(101000))])

    def test_no_risk_at_flat_and_no_unarmed_profit_trail(self):
        self.assertEqual(self.b.risk_decision(D(100000), D(100000)), [])
        self.b.s['high'] = '100100'
        tags = [h['tag'] for h in self.b.risk_decision(D(99800), D(99800))]
        self.assertNotIn('profit_trail', tags)

    def test_strictest_rule_zero_wins_and_latches_once(self):
        self.api.equity = '99100'
        self.api.position_items = [self.pos()]
        self.b.risk_check()
        self.assertEqual(D(self.api.posts[0]['qty']), 400)
        first = len(self.api.posts)
        self.b.risk_check()
        self.assertEqual(len(self.api.posts), first)
        self.assertTrue(self.b.s['halt_add'])

    def test_daily_half_reduces_proportionally(self):
        self.api.equity = '99650'
        self.api.position_items = [self.pos(), self.pos('IEF', '20')]
        self.b.risk_check()
        self.assertEqual([D(x['qty']) for x in self.api.posts], [200, 10])

    def test_ten_percent_cap(self):
        self.api.equity = '99450'
        self.api.position_items = [self.pos()]
        self.b.risk_check()
        self.assertEqual(D(self.api.posts[0]['qty']), D('300.55'))

    def test_interrupted_risk_plan_is_resumed(self):
        self.api.equity = '99650'
        self.api.position_items = [self.pos()]
        self.api.results = [{'status': 'accepted', 'filled_qty': '0'}]
        with self.assertRaises(RuntimeError):
            self.b.risk_check()
        self.api.current.update(status='filled', filled_qty='200')
        self.b.risk_check()
        self.assertEqual(len(self.api.posts), 1)
        self.assertTrue(all(p['done'] for p in self.b.s['risk_plans'].values()))

    def test_previous_close_anchor_captures_overnight_loss(self):
        self.clock.value = datetime.fromisoformat('2026-12-24T15:10:00+00:00')
        self.api.points = [{'time': '2026-12-23T21:00:00Z', 'equity': '99700'},
                           {'time': '2026-12-24T15:00:00Z', 'equity': '99500'}]
        self.api.equity = '99500'
        equity, anchor = self.b.snapshot()
        self.assertEqual(anchor, 99700)
        self.assertEqual(D(self.b.s['dec23_return']), D('-0.003'))
        self.assertLess(equity / anchor - 1, D('-0.002'))

    def test_missing_close_refuses_day_two(self):
        self.clock.value = datetime.fromisoformat('2026-12-24T15:10:00+00:00')
        with self.assertRaisesRegex(RuntimeError, 'close'):
            self.b.snapshot()

    def test_stale_close_refuses_day_two(self):
        self.clock.value = datetime.fromisoformat('2026-12-24T15:10:00+00:00')
        self.api.points = [{'time': '2026-12-23T20:00:00Z', 'equity': '100000'}]
        with self.assertRaisesRegex(RuntimeError, 'stale'):
            self.b.snapshot()

    def test_cancel_second_stock_tranche_keeps_ief(self):
        self.clock.value = datetime.fromisoformat('2026-12-24T15:10:00+00:00')
        self.b.s['dec23_return'] = '-0.003'
        self.b.risk_check = lambda: None
        self.b.tranche('tranche2')
        self.assertEqual([x['symbol'] for x in self.api.posts], ['IEF'])

    def test_halted_additions_never_recover(self):
        self.b.s['halt_add'] = True
        self.b.tranche('tranche1')
        self.assertFalse(self.api.posts)

    def test_tranche1_real_flow_and_restart_no_duplicate(self):
        self.b.tranche('tranche1')
        self.b.tranche('tranche1')
        self.assertEqual(len(self.api.posts), 5)
        self.assertEqual([D(x['notional']) for x in self.api.posts], list(map(D, self.c['tranche1'].values())))
        self.assertTrue(all(x['asset_class'] == 'stock' and 'qty' not in x for x in self.api.posts))

    def test_pacing_includes_confirmation_time(self):
        self.c.update(interval_seconds=120, confirm_seconds=60)
        stamps = []
        self.api.on_post = lambda body: stamps.append(self.clock.now())
        self.b.tranche('tranche1')
        self.assertEqual([(b-a).total_seconds() for a,b in zip(stamps, stamps[1:])], [120]*4)

    def test_regular_session_and_holiday_and_half_day(self):
        for stamp in ['2026-12-25T15:00:00+00:00', '2026-12-24T18:00:00+00:00', '2026-12-23T14:29:59+00:00']:
            self.clock.value = datetime.fromisoformat(stamp)
            with self.assertRaises(RuntimeError):
                self.b.session()

    def test_buy_deadline_and_wrong_tranche_day(self):
        self.clock.value = datetime.fromisoformat('2026-12-23T16:00:00+00:00')
        with self.assertRaises(RuntimeError):
            self.b.tranche('tranche1')
        self.clock.value = datetime.fromisoformat('2026-12-24T15:15:00+00:00')
        with self.assertRaises(RuntimeError):
            self.b.tranche('tranche1')

    def test_no_short_or_nonstock_or_unknown_symbol(self):
        for changes in [{'qty':'-1'}, {'asset_class':'crypto'}, {'symbol':'BAD'}]:
            self.api.position_items = [dict(self.pos(), **changes)]
            with self.assertRaises(RuntimeError):
                self.b.positions()

    def test_new_sell_never_exceeds_held_long(self):
        self.api.position_items = [self.pos(qty='1')]
        with self.assertRaisesRegex(RuntimeError, 'exceeds'):
            self.b.execute('oversell', 'SPY', 'sell', '2', 'qty')
        self.assertFalse(self.api.posts)

    def test_historical_high_arms_profit_trail(self):
        self.b.s['high'] = '100600'
        hits = self.b.risk_decision(D('100348.50'), D('100348.50'))
        self.assertIn('profit_trail', [h['tag'] for h in hits])

    def test_final_residual_is_rechecked_and_sold(self):
        self.clock.value = datetime.fromisoformat('2026-12-30T20:15:00+00:00')
        self.api.position_items = [self.pos(qty='10')]
        self.api.results = [
            {'status': 'cancelled', 'filled_qty': '2'},
            {'status': 'filled', 'filled_qty': '4'},
            {'status': 'filled', 'filled_qty': '2'},
            {'status': 'filled', 'filled_qty': '2'}]
        def reduce(body):
            qty = D(self.api.position_items[0]['qty']) - D(self.api.current['filled_qty'])
            self.api.position_items = [self.pos(qty=str(qty))] if qty else []
        self.api.on_post = reduce
        self.b.final_sell()
        self.assertEqual([D(b['qty']) for b in self.api.posts], [10, 4, 2, 2])
        self.assertTrue(self.b.s['final_flat'])

    def test_final_sell_order_and_1535_residual_check(self):
        self.clock.value = datetime.fromisoformat('2026-12-30T20:15:00+00:00')
        self.api.position_items = [self.pos(s, '1') for s in self.c['final_order']]
        def remove(body):
            self.api.position_items = [p for p in self.api.position_items if p['symbol'] != body['symbol']]
        self.api.on_post = remove
        self.b.final_sell()
        self.assertEqual([p['symbol'] for p in self.api.posts], self.c['final_order'])
        self.assertEqual(self.clock.now().hour, 20)
        self.assertEqual(self.clock.now().minute, 35)
        self.assertTrue(self.b.s['final_flat'])


class MainTests(unittest.TestCase):
    def test_copy_readonly_source_bytes_and_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy(ROOT/'main.py', root/'main.py')
            payload = b'{"handle":"test-fixture","order":{},"receipt":{}}\n'
            source = root/'PREDICTED.json'
            source.write_bytes(payload)
            source.chmod(0o444)
            out = root/'out'
            env = dict(os.environ, MAKEFUN_OUTPUT_DIR=str(out))
            for _ in range(2):
                result = subprocess.run([sys.executable, '-P', '-s', str(root/'main.py')], env=env, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((out/'PREDICTED.json').read_bytes(), payload)
                self.assertEqual((out/'PREDICTED.json').stat().st_mode & 0o777, 0o644)
            self.assertEqual(source.stat().st_mode & 0o777, 0o444)

    def test_absent_artifact_is_explicit_and_exit_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy(ROOT/'main.py', root/'main.py')
            out = root/'out'
            result = subprocess.run([sys.executable, str(root/'main.py')],
                                    env=dict(os.environ, MAKEFUN_OUTPUT_DIR=str(out)), capture_output=True)
            self.assertEqual(result.returncode, 0)
            self.assertFalse((out/'PREDICTED.json').exists())
            self.assertIn('pending', (out/'PHASE1_NOT_BOUND.txt').read_text())


if __name__ == '__main__':
    unittest.main()
