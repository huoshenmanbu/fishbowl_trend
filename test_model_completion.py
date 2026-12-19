"""Deterministic regression tests; no external network or production-state writes."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pandas as pd

from index_trend_analyzer import IndexTrendAnalyzer
from index_data_source import IndexDataSource
from trend_reporter import TrendReporter


def quotes(prices, volumes=None):
    return pd.DataFrame({'trade_date': pd.bdate_range('2026-08-03', periods=len(prices)),
                         'close': prices, 'volume': volumes or [100] * len(prices)})


class ModelCompletionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = {'A': quotes([100] * 19 + [90, 110])}
        self.fetch = Mock(side_effect=lambda code, *args, **kwargs: self.data.get(code, pd.DataFrame()).copy())
        self.analyzer = IndexTrendAnalyzer.__new__(IndexTrendAnalyzer)
        self.analyzer.data_source = SimpleNamespace(get_index_quote=self.fetch)
        self.analyzer.ma_period = 20
        self.analyzer.status_path = self.temp.name
        self.analyzer.history_status = {}

    def test_twenty_rows_keep_previous_close_and_short_mas(self):
        self.data['A'] = quotes([100] * 19 + [110])
        row = self.analyzer.analyze_index_trend('A', 'A', as_of='2026-08-28')
        self.assertEqual(row['price_change_pct'], 10)
        self.assertEqual(row['threshold'], 100.5)
        self.assertTrue(row['ma5_ma10_signal'])
        self.assertIsNone(row['status_change_time'])
        self.assertIsNone(row['interval_change_pct'])

    def test_replay_preserves_live_state(self):
        members = [{'code': 'A', 'name': 'A'}]
        self.analyzer.analyze_all_indices(members)
        path = Path(self.temp.name, 'trend_status_history.json')
        live = path.read_bytes()
        rows = self.analyzer.analyze_all_indices(members, as_of='2026-08-28')
        self.assertEqual(rows[0]['trade_date'], '2026-08-28')
        self.assertEqual(path.read_bytes(), live)
        self.assertEqual(self.analyzer.history_status, json.loads(live))
        self.assertEqual(self.fetch.call_args.kwargs['min_rows'], 20)

    def test_transition_is_historical_and_uses_previous_close(self):
        row = self.analyzer.analyze_index_trend('A', 'A', as_of='2026-08-31')
        self.assertEqual(row['status_change_time'], '2026-08-31')
        self.assertEqual(row['status_change_price'], 90)
        self.assertEqual(row['interval_change_pct'], 22.22)
        self.assertTrue(row['is_status_change'])
        self.analyzer.history_status['A'] = {'status': 'YES', 'status_change_time': 'wrong'}
        again = self.analyzer.analyze_index_trend('A', 'A', as_of='2026-08-31')
        self.assertEqual(again['status_change_time'], row['status_change_time'])

    def test_volume_excludes_current_day_and_requires_five_valid_days(self):
        self.data['A'] = quotes([100] * 21, [100] * 20 + [200])
        row = self.analyzer.analyze_index_trend('A', 'A', as_of='2026-08-31')
        self.assertEqual(row['volume_ratio'], 2)
        self.data['A'].loc[18, 'volume'] = 0
        self.assertIsNone(self.analyzer.analyze_index_trend('A', 'A')['volume_ratio'])

    def test_rank_change_recomputed_same_day_and_grouped(self):
        self.data['B'] = quotes([100] * 19 + [110, 90])
        self.data['C'] = quotes([100] * 19 + [110, 90])
        instruments = [{'code': code, 'name': code, 'group': 'sector' if code == 'C' else 'market'} for code in 'ABC']
        first = self.analyzer.analyze_all_indices(instruments, True, '2026-08-31')
        second = self.analyzer.analyze_all_indices(instruments, True, '2026-08-31')
        a, b, c = (next(row for row in first if row['index_code'] == code) for code in 'ABC')
        self.assertEqual((a['rank'], a['rank_change']), (1, 1))
        self.assertEqual((b['rank'], b['rank_change']), (2, -1))
        self.assertEqual((c['rank'], c['rank_change']), (1, 0))
        self.assertEqual([(r['rank'], r['rank_change']) for r in first], [(r['rank'], r['rank_change']) for r in second])
        self.assertTrue(self.fetch.call_args.kwargs['force_refresh'])
        self.assertEqual(len(list(Path(self.temp.name).glob('rank_history/market/*.json'))), 1)

    def test_missing_rows_remain_and_suppress_incomparable_ranks(self):
        rows = self.analyzer.analyze_all_indices([{'code': code, 'name': code} for code in ('A', 'missing')], as_of='2026-08-31')
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[-1]['status'], 'MISSING')
        self.assertIsNone(rows[0]['rank_change'])
        self.assertIsNone(rows[-1]['rank'])
        json.dumps(rows, allow_nan=False)
        html = TrendReporter().generate_html_report(rows)
        self.assertIn('量比', html)
        self.assertIn('排名变化', html)
        self.assertIn('缺失', html)
        self.assertIn('区间涨跌幅', TrendReporter().generate_text_report(rows))

    def test_historical_cutoff_no_future_leakage_and_sorted_dates(self):
        self.data['A'] = quotes([100] * 19 + [90, 110, 200]).iloc[::-1]
        row = self.analyzer.analyze_index_trend('A', 'A', as_of='2026-08-31')
        self.assertEqual(row['current_price'], 110)
        self.assertEqual(row['trade_date'], '2026-08-31')

    def test_holiday_quote_compares_on_shared_calendar(self):
        self.data['B'] = quotes([100] * 19 + [105])  # B closed on Aug 31
        rows = self.analyzer.analyze_all_indices([{'code': c, 'name': c} for c in 'AB'], as_of='2026-08-31')
        b = next(r for r in rows if r['index_code'] == 'B')
        self.assertEqual(b['trade_date'], '2026-08-28')
        self.assertEqual(b['rank_reference_date'], '2026-08-28')
        self.assertEqual(b['rank_change'], -1)

    def test_export_escapes_untrusted_names_and_splits_groups(self):
        rows = self.analyzer.analyze_all_indices([{'code': 'A', 'name': '<script>alert(1)</script>', 'group': 'sector'}], as_of='2026-08-31')
        html = TrendReporter().generate_html_report(rows)
        self.assertNotIn('<script>', html)
        self.assertIn('&lt;script&gt;', html)
        self.assertIn('板块轮动', html)


class RoutingCompletionTests(unittest.TestCase):
    def test_short_cache_and_short_primary_fall_back(self):
        args = ('932000', '2026-08-01', '2026-08-31')
        self.ds.ths_official = SimpleNamespace(is_enabled=lambda: True,
            get_index_quote=lambda *args: (quotes([99]), ''))
        self.assertEqual(len(self.ds.get_index_quote(*args)), 1)
        with patch.object(self.ds, '_fetch_from_csindex', return_value=quotes([100] * 21)) as fallback:
            for _ in range(2):
                self.assertEqual(len(self.ds.get_index_quote(*args, min_rows=20)), 21)
            fallback.assert_called_once()
        self.assertEqual(self.ds.get_last_fetch_meta('932000')['source'], 'csindex')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ds = IndexDataSource()
        self.ds.cache_path = self.temp.name
        self.ds.ths_official = SimpleNamespace(is_enabled=lambda: False)

    def test_csi_2000_is_no_longer_short_circuited(self):
        with patch.object(self.ds, '_fetch_from_csindex', return_value=quotes([100] * 21)) as fetch:
            df = self.ds.get_index_quote('932000', '2026-08-01', '2026-08-31', True)
        self.assertEqual(len(df), 21)
        fetch.assert_called_once()
        self.assertEqual(self.ds.get_last_fetch_meta('932000')['source'], 'csindex')

    def test_gold_routes_to_spot_and_ignores_legacy_futures_cache(self):
        quotes([999] * 21).to_csv(Path(self.temp.name) / 'AUUSDO_20260831.csv', index=False)
        with patch.object(self.ds, '_fetch_spot_metals', return_value=quotes([100] * 21)) as fetch:
            df = self.ds.get_index_quote('AUUSDO', '2026-08-01', '2026-08-31')
        fetch.assert_called_once()
        self.assertEqual(df.iloc[-1]['close'], 100)

    def test_official_adapter_still_has_priority(self):
        self.ds.ths_official = SimpleNamespace(is_enabled=lambda: True, get_index_quote=lambda *args: (quotes([100] * 21), ''))
        with patch.object(self.ds, '_fetch_from_csindex', side_effect=AssertionError('must not use fallback')):
            self.assertEqual(len(self.ds.get_index_quote('932000', '2026-08-01', '2026-08-31', True)), 21)
        self.assertEqual(self.ds.get_last_fetch_meta('932000')['source'], 'ths_official')

    def test_cache_respects_window_and_preserves_source(self):
        with patch.object(self.ds, '_fetch_global_index', return_value=quotes([100] * 21)) as fetch:
            self.ds.get_index_quote('N225', '2026-08-01', '2026-08-31')
            self.ds.get_index_quote('N225', '2026-08-01', '2026-08-31')
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(self.ds.get_last_fetch_meta('N225')['source'], 'yahoo_index')
            narrower = self.ds.get_index_quote('N225', '2026-08-10', '2026-08-31')
            self.assertEqual(fetch.call_count, 1)
            self.assertGreaterEqual(narrower.iloc[0]['trade_date'], pd.Timestamp('2026-08-10'))
            self.ds.get_index_quote('N225', '2026-07-01', '2026-08-31')
            self.assertEqual(fetch.call_count, 2)

    def test_every_screenshot_instrument_is_configured(self):
        config = json.loads(Path('config/index_config.json').read_text(encoding='utf-8'))
        self.assertEqual(len(config['indices']), 20)
        self.assertEqual(len(config['sectors']), 14)
        codes = [item['code'] for key in ('indices', 'sectors') for item in config[key]]
        self.assertEqual(len(set(codes)), 34)

    def test_wider_cache_is_clipped_for_historical_report(self):
        with patch.object(self.ds, '_fetch_global_index', return_value=quotes([100] * 21 + [999])) as fetch:
            self.ds.get_index_quote('N225', '2026-08-02', '2026-09-01')
            df = self.ds.get_index_quote('N225', '2026-08-01', '2026-08-31')
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(df.iloc[-1]['close'], 100)
        self.assertEqual(str(df.iloc[-1]['trade_date'].date()), '2026-08-31')

    def test_cache_write_failure_does_not_discard_valid_quote(self):
        with patch.object(self.ds, '_fetch_global_index', return_value=quotes([100] * 21)), \
                patch.object(pd.DataFrame, 'to_csv', side_effect=OSError('read-only disk')):
            df = self.ds.get_index_quote('N225', '2026-08-01', '2026-08-31', True)
        self.assertEqual(len(df), 21)
        self.assertEqual(self.ds.get_last_fetch_meta('N225')['data_quality'], 'fresh')


class WebRefreshRegressionTests(unittest.TestCase):
    def test_public_dashboard_is_read_only(self):
        import web.server as server
        client = server.app.test_client()
        with patch.object(server, 'refresh_lock') as lock, patch.object(server.threading, 'Thread') as thread:
            self.assertEqual(client.post('/api/refresh', json={'run': True}).status_code, 403)
            self.assertEqual(client.get('/api/refresh/status').status_code, 403)
            lock.assert_not_called()
            thread.assert_not_called()
        with client.get('/') as page:
            html = page.get_data(as_text=True)
            self.assertIn('/api/latest', html)
            for marker in ('/api/refresh', 'manualRefresh', 'refreshBtn'):
                self.assertNotIn(marker, html)

    def test_overlapping_report_writers_and_failed_serialization(self):
        import os
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier, local
        from atomic_json import write_json

        barrier = Barrier(2)
        writer = local()
        replace = os.replace

        def synchronized_replace(source, destination):
            if not getattr(writer, 'ready', False):
                writer.ready = True
                barrier.wait(timeout=5)
            replace(source, destination)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, 'latest.json')
            with patch('atomic_json.os.replace', synchronized_replace), ThreadPoolExecutor(2) as pool:
                jobs = [pool.submit(write_json, path, {'run': n}) for n in (1, 2)]
                for job in jobs:
                    job.result()
            completed = path.read_bytes()
            self.assertIn(json.loads(completed), [{'run': 1}, {'run': 2}])
            with self.assertRaises(ValueError):
                write_json(path, {'invalid': float('nan')})
            self.assertEqual(path.read_bytes(), completed)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_refresh_preserves_python_environment_and_windows_clock(self):
        import os
        import sys
        import web.server as server
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(server, 'DATA_PATH', Path(directory, 'latest.json')), \
                patch.dict(server.app.config, ALLOW_MANUAL_REFRESH=True), \
                patch.dict(os.environ, {'TZ': 'Asia/Shanghai'}), \
                patch.object(server.threading, 'Thread') as thread, \
                patch.object(server.subprocess, 'run', return_value=SimpleNamespace(returncode=0)) as run:
            os.environ.pop('PYTHON', None)
            response = server.app.test_client().post('/api/refresh', json={'run': True})
            self.assertEqual(response.status_code, 200)
            client = server.app.test_client()
            self.assertTrue(client.get('/api/refresh/status').get_json()['running'])
            self.assertFalse(client.post('/api/refresh', json={'run': True}).get_json()['triggered_run'])
            thread.call_args.kwargs['target']()
            self.assertFalse(client.get('/api/refresh/status').get_json()['running'])
            self.assertEqual(run.call_args.args[0][0], sys.executable)
            if os.name == 'nt':
                self.assertNotIn('TZ', run.call_args.kwargs['env'])
            else:
                self.assertEqual(run.call_args.kwargs['env']['TZ'], 'Asia/Shanghai')


if __name__ == '__main__':
    unittest.main()
