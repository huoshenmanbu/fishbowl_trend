from concurrent.futures import Future
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
import pandas as pd
import pytz
import market_scheduler as scheduler


class ScheduleTests(TestCase):
    def test_us_daylight_winter_and_half_day(self):
        zone = pytz.timezone('America/New_York')
        for day, close, expected in [
            ('2026-07-06', '16:00', ['23:40', '04:15']),
            ('2026-12-10', '16:00', ['00:40', '05:15']),
            ('2026-11-27', '13:00', ['00:40', '02:15']),
        ]:
            calendar = SimpleNamespace(tz=zone, is_session=lambda _: True,
                session_open=lambda _: pd.Timestamp(day+' 09:30', tz=zone),
                session_close=lambda _: pd.Timestamp(day+' '+close, tz=zone))
            now = pd.Timestamp(day+' 14:00', tz=zone)
            slots = scheduler.equity_slots(now, 'XNYS', calendar)
            self.assertEqual([at.astimezone(scheduler.BJ).strftime('%H:%M') for at, _, _ in slots], expected)
            calendar.is_session = lambda _: False
            self.assertEqual(scheduler.equity_slots(now, 'XNYS', calendar), [])

    def test_close_retries_only_missing_members(self):
        now = pd.Timestamp('2026-12-10 15:05', tz=scheduler.BJ)
        session = now.date().isoformat()
        frame = pd.DataFrame({'trade_date': [pd.Timestamp(session)], 'close': [100]})
        members = [{'code': code} for code in ('399300', '399905')]
        executor = Mock()
        calls = []

        def submit(_, code, end, expected):
            calls.append(code)
            future = Future()
            future.set_result(frame if code == '399300' else pd.DataFrame())
            return future

        executor.submit.side_effect = submit
        collector = scheduler.Collector(executor, {'XSHG': SimpleNamespace(tz=scheduler.BJ)},
                                        {'ma_period': 20}, members, {})
        with patch.object(scheduler, 'due_slots', return_value={'XSHG': (now, True, session)}), \
             patch.object(scheduler, 'publish'), patch.object(scheduler, 'write_json'):
            for minute in (0, 1, 6, 7, 12, 13, 18):
                with patch.object(scheduler.time, 'time', return_value=1000+minute*60):
                    collector.tick(now + timedelta(minutes=minute))
        self.assertEqual(calls, ['399300', '399905', '399300', '399905', '399905'])
        entries = next(iter(collector.state.values()))
        self.assertEqual(entries['399300']['close_status'], '收盘后已复核')
        self.assertFalse(entries['399905']['fresh'])

    def test_intraday_quote_cannot_confirm_close(self):
        cutoff = pd.Timestamp('2026-12-10 15:00', tz=scheduler.BJ)
        for stamp in (cutoff - timedelta(minutes=5), '2026-12-10 14:55', cutoff + timedelta(days=1)):
            frame = pd.DataFrame({'quote_as_of': [stamp], 'close': [100]})
            self.assertEqual(scheduler.close_result(frame, None, cutoff)[0], '待确认')
        frame = pd.DataFrame({'quote_as_of': [cutoff], 'close': [100]})
        self.assertEqual(scheduler.close_result(frame, None, cutoff)[0], '已确认')

    def test_old_cache_stays_lagging_when_collector_publishes_new_report(self):
        with TemporaryDirectory() as directory:
            path = Path(directory, 'v3_399905_2026-12-10.csv')
            pd.DataFrame({'trade_date': ['2026-12-10'], 'close': [100]}).to_csv(path, index=False)
            source = scheduler.SnapshotSource(directory, {'XSHG': '2026-12-11'}, {})
            self.assertFalse(source.get_index_quote('399905', '2026-12-01', '2026-12-11').empty)
            self.assertEqual(source.get_last_fetch_meta('399905')['data_quality'], 'lagging')

    def test_slow_china_requests_leave_capacity_for_foreign_market(self):
        now = pd.Timestamp('2026-12-10 14:40', tz=scheduler.BJ)
        session = now.date().isoformat()
        members = [{'code': code} for code in ('399300', '399905', '932000', 'N225')]
        executor = Mock()
        executor.submit.side_effect = lambda *args: Future()
        collector = scheduler.Collector(executor, {}, {'ma_period': 20}, members, {})
        slots = {'XSHG': (now, False, session)}
        with patch.object(scheduler, 'due_slots', return_value=slots):
            collector.tick(now)
            self.assertEqual(set(collector.pending), {'399300', '399905'})
            slots['XTKS'] = (now, True, session)
            collector.tick(now)
            self.assertIn('N225', collector.pending)

    def test_collection_lock_is_exclusive_and_released(self):
        with TemporaryDirectory() as directory:
            with scheduler.collection_lock(directory) as first:
                self.assertTrue(first)
                with scheduler.collection_lock(directory) as second:
                    self.assertFalse(second)
            with scheduler.collection_lock(directory) as released:
                self.assertTrue(released)

    def test_spot_calendar_filters_each_beijing_slot(self):
        now = pd.Timestamp('2026-12-12', tz=scheduler.BJ)
        calendar = Mock()
        calendar.is_open_on_minute.side_effect = [True, False, False, False]
        with patch.dict(scheduler.os.environ, {'FISHBOWL_SPOT_CALENDAR': ''}), \
             patch.object(scheduler.Path, 'exists', return_value=False), \
             patch.object(scheduler, 'default_metal_calendar', return_value=calendar):
            self.assertEqual([at.hour for at, _, _ in scheduler.spot_slots(now)], [2])

    def test_manual_refresh_retains_verified_bar_and_rechecks_changed_price(self):
        now = pd.Timestamp('2026-12-11 15:12', tz=scheduler.BJ)
        at = now - timedelta(minutes=7)
        session = '2026-12-11'
        entry = dict(done=True, attempts=2, next=1300, signature=[None, None, None, 100, None],
                     close_status='收盘后已复核', fresh=True, session=session)
        key = 'XSHG/' + at.isoformat()
        state = {key: {'399905': entry}}
        executor = Mock()
        collector = scheduler.Collector(executor, {'XSHG': SimpleNamespace(tz=scheduler.BJ)},
                                        {'ma_period': 20}, [{'code': '399905'}], state)
        with patch.object(scheduler, 'due_slots', return_value={'XSHG': (at, True, session)}), \
             patch.object(scheduler.time, 'time', return_value=1100), \
             patch.object(scheduler, 'publish'), patch.object(scheduler, 'write_json'):
            for price, status, count in [(100, '收盘后已复核', 2), (101, '待确认', 0)]:
                manual = set()
                future = Future()
                future.set_result(pd.DataFrame({'trade_date': [pd.Timestamp(session)], 'close': [price]}))
                executor.submit.return_value = future
                collector.tick(now, manual)
                collector.tick(now, manual)
                self.assertEqual(state[key]['399905']['close_status'], status)
                self.assertEqual(state[key]['399905']['attempts'], count)
            with patch.object(scheduler.time, 'time', return_value=1401):
                later = now + timedelta(hours=2)
                collector.tick(later)
                self.assertIn('399905', collector.pending)
                collector.tick(later)
                self.assertEqual(state[key]['399905']['close_status'], '收盘后已复核')

    def test_missed_intraday_slot_and_cached_read(self):
        import os
        at = pd.Timestamp('2026-12-11 14:30', tz=scheduler.BJ)
        due = {'XSHG': (at, False, '2026-12-11')}
        with TemporaryDirectory() as directory:
            path = Path(directory, 'v3_399905_2026-12-11.csv')
            pd.DataFrame({'trade_date': ['2026-12-11'], 'close': [100]}).to_csv(path, index=False)
            old = (at - timedelta(hours=4)).timestamp()
            os.utime(path, (old, old))
            with patch.object(pd, 'read_csv', wraps=pd.read_csv) as reader:
                for minutes, quality in [(1, 'cache_fresh'), (6, 'lagging')]:
                    source = scheduler.SnapshotSource(directory, {'XSHG': '2026-12-11'}, {}, due,
                                                       at + timedelta(minutes=minutes))
                    source.get_index_quote('399905', '2026-12-01', '2026-12-11')
                    self.assertEqual(source.meta['399905']['data_quality'], quality)
                self.assertEqual(reader.call_count, 1)

    def test_spot_session_across_beijing_midnight(self):
        for hour, day in [(2, '2026-12-10'), (8, '2026-12-11'), (20, '2026-12-11')]:
            at = pd.Timestamp('2026-12-11', tz=scheduler.BJ) + timedelta(hours=hour, minutes=10)
            self.assertEqual(scheduler.expected_date('spot', at, '2026-12-11'), day)

    def test_429_cooldown_shared_by_provider_sessions(self):
        request = SimpleNamespace(url='https://example.test/bars')
        clock = [0.0]
        def advance(seconds):
            clock[0] += seconds
        with patch.object(scheduler.ProviderAdapter, 'next_request', {}), \
             patch.object(scheduler.time, 'monotonic', side_effect=lambda: clock[0]), \
             patch.object(scheduler.time, 'sleep', side_effect=advance), \
             patch.object(scheduler.HTTPAdapter, 'send', side_effect=[
                 SimpleNamespace(status_code=429, headers={'Retry-After': '12'}),
                 SimpleNamespace(status_code=200)]):
            scheduler.ProviderAdapter().send(request)
            scheduler.ProviderAdapter().send(request)
            self.assertEqual(clock[0], 12)
