import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from atomic_json import deviation_history, previous_deviations, write_json, write_latest_report


def report(day, value):
    return {'report_date': day, 'results': [
        {'group': 'sector', 'index_code': 'A', 'deviation_rate': value},
        {'group': 'sector', 'index_code': 'B', 'deviation_rate': None},
    ]}


class DeviationHistoryTests(unittest.TestCase):
    def test_live_snapshot_takes_priority_and_preserves_rounded_status(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            live = report('2026-10-12', 0.0)
            live['results'][0]['status'] = 'NO'
            write_json(root / 'deviations_2026-10-12.json', live)
            write_json(root / 'trend_result_2026-10-12.json', report('2026-10-12', 1))
            write_json(root / 'trend_result_2026-10-09.json', report('2026-10-09', 2))
            history = list(deviation_history(root, '2026-10-13'))
            self.assertEqual([d['report_date'] for d in history], ['2026-10-12', '2026-10-09'])
            self.assertEqual(history[0]['results'][0]['status'], 'NO')

    def test_rollover_preserves_last_value_across_weekend(self):
        with TemporaryDirectory() as folder:
            path = Path(folder, 'latest_trend_result.json')
            write_json(path, report('2026-10-09', -1))
            write_latest_report(path, report('2026-10-09', 0))
            self.assertIsNone(previous_deviations(path.parent, '2026-10-09'))
            write_latest_report(path, report('2026-10-12', 2))
            write_latest_report(path, report('2026-10-12', 3))
            previous = previous_deviations(path.parent, '2026-10-12')
            self.assertEqual(previous['report_date'], '2026-10-09')
            self.assertEqual(previous['results'], report('2026-10-09', 0)['results'][:1])

    def test_dated_fallback_excludes_future_and_corrupt_data(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            write_json(root / 'trend_result_2026-10-12.json', report('2026-10-12', 1))
            write_json(root / 'trend_result_2026-10-15.json', report('2026-10-15', 4))
            (root / 'deviations_2026-10-13.json').write_text('{')
            self.assertEqual(previous_deviations(root, '2026-10-14')['report_date'], '2026-10-12')
