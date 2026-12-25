from datetime import date, datetime, timedelta

from odoo.tests import TransactionCase


class TestDay(TransactionCase):
    def setUp(self):
        super().setUp()
        self.store = self.env['gt.pos.z.store'].new(dict(timezone='Asia/Kolkata', business_day_cutoff=300))

    def test_06_midnight(self):
        self.assertEqual(self.store._business_date('2026-12-25 18:30:00'), date(2026, 12, 25))
        self.assertEqual(self.store._business_date('2026-12-25 20:45:00'), date(2026, 12, 25))

    def test_07_cutoff(self):
        self.assertEqual(self.store._business_date('2026-12-25 23:30:00'), date(2026, 12, 26))

    def test_08_before(self):
        self.assertEqual(self.store._business_date('2026-12-25 23:29:59'), date(2026, 12, 25))

    def test_09_rollovers(self):
        for month in (1, 12):
            day = date(2026, month, 31)
            end = self.store._period(day)[1]
            self.assertEqual(self.store._business_date(end), day + timedelta(days=1))

    def test_10_leap(self):
        self.assertEqual(self.store._business_date('2024-02-29 23:29:59'), date(2024, 2, 29))

    def check_dst(self, day, minutes, expected, duration):
        self.store.timezone = 'America/New_York'
        self.store.business_day_cutoff = minutes
        start, end = self.store._period(day)
        self.assertEqual(start, expected)
        self.assertEqual(end - start, timedelta(hours=duration))
        for instant in (start, end - timedelta(seconds=1)):
            self.assertEqual(self.store._business_date(instant), day)
        self.assertEqual(self.store._business_date(start - timedelta(seconds=1)), day - timedelta(days=1))
        self.assertEqual(self.store._business_date(end), day + timedelta(days=1))

    def test_11_gap(self):
        self.check_dst(date(2026, 3, 8), 150, datetime(2026, 3, 8, 7), 23.5)
        self.check_dst(date(2026, 3, 8), 0, datetime(2026, 3, 8, 5), 23)

    def test_12_fold(self):
        self.check_dst(date(2026, 11, 1), 90, datetime(2026, 11, 1, 5, 30), 25)
        self.assertEqual(self.store._business_date('2026-11-01 06:05:00'), date(2026, 11, 1))
