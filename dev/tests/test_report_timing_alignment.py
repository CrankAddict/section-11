"""Offline regression tests for per-activity report clock alignment."""
import copy
import importlib.util
import os
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
SYNC_PATH = Path(os.environ.get('SECTION11_SYNC_PATH', ROOT / 'examples/sync.py'))
spec = importlib.util.spec_from_file_location('timing_sync', SYNC_PATH)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class TimingAlignment(unittest.TestCase):
    def setUp(self):
        self.sync = module.IntervalsSync.__new__(module.IntervalsSync)
        self.sync.debug = False
        self.sync.week_start_day = 0
        self.sync.zone_preference = {}
        self.sync.report_main_sports = []

    def activity(self, aid='ride', moving=6000, zone_seconds=6001):
        return {'id': aid, 'type': 'VirtualRide',
                'start_date_local': '2026-12-04T10:00:00',
                'moving_time': moving, 'icu_training_load': 60,
                'icu_zone_times': [{'id': 'Z2', 'secs': zone_seconds}]}

    def report(self, activities):
        return self.sync._report_intensity(
            activities, '2026-12-01', '2026-12-04', as_of='2026-12-04')

    def assert_alignment(self, activities, expected):
        original = copy.deepcopy(activities)
        report = self.report(activities)
        coverage = report['sports']['cycling']['by_basis'][0]['coverage']
        self.assertEqual(coverage['status'],
                         'complete_observed_sessions' if expected else 'partial')
        comparison = self.sync._report_intensity_comparison(report, report)
        self.assertEqual(comparison['lines'][0]['status'],
                         'complete_observed_sessions' if expected else 'unavailable_or_partial')
        self.assertEqual(activities, original)
        return report

    def test_exact_and_one_second_both_directions(self):
        for delta in (-1, 0, 1):
            with self.subTest(delta=delta):
                self.assert_alignment([self.activity(zone_seconds=6000 + delta)], True)

    def test_larger_or_missing_moving_time_stays_partial(self):
        for moving in (5999, 6003, 5999.9, None, -1):
            with self.subTest(moving=moving):
                self.assert_alignment([self.activity(moving=moving)], False)

    def test_tolerance_is_per_activity_not_period(self):
        report = self.assert_alignment([self.activity(str(i)) for i in range(4)], True)
        coverage = report['sports']['cycling']['by_basis'][0]['coverage']
        self.assertEqual(coverage['zone_seconds'], 24004)
        self.assertEqual(coverage['known_moving_seconds'], 24000)
        self.assert_alignment([self.activity('a', zone_seconds=6002),
                               self.activity('b', zone_seconds=5998)], False)

    def test_missing_zones_remain_partial(self):
        missing = self.activity('missing')
        missing.pop('icu_zone_times')
        self.assert_alignment([self.activity(), missing], False)

    def test_hr_mapping_accepts_one_second(self):
        self.sync.zone_preference = {'cycling': 'hr'}
        ride = self.activity()
        ride.pop('icu_zone_times')
        ride['icu_hr_zone_times'] = [6001, 0, 0, 0, 0]
        self.assert_alignment([ride], True)


if __name__ == '__main__':
    unittest.main()
