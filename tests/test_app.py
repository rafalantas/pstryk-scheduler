import unittest
from datetime import date
from unittest.mock import patch, Mock

from app import WARSAW, choose_cheapest, local_day_window, target_day_for


class PriceSelectionTests(unittest.TestCase):
    def test_selects_absolute_minimum_full_price(self):
        frames = [
            {"start": "2026-12-05T10:00:00Z", "metrics": {"pricing": {"full_price": 2.0, "is_cheap": True}}},
            {"start": "2026-12-05T11:00:00Z", "metrics": {"pricing": {"full_price": 1.2, "is_cheap": False}}},
            {"start": "2026-12-05T12:00:00Z", "metrics": {"pricing": {"full_price": 1.2}}},
        ]
        result = choose_cheapest(frames)
        self.assertEqual(result["price"], 1.2)
        self.assertEqual(result["hour"], "12:00")  # 11:00 UTC is noon in Warsaw (winter)
        self.assertEqual(result["date"], "2026-12-05")

    def test_dst_day_lengths(self):
        self.assertEqual(local_day_window(date(2026, 3, 29))[2], 23)
        self.assertEqual(local_day_window(date(2026, 10, 25))[2], 25)
        self.assertEqual(local_day_window(date(2026, 12, 5))[2], 24)

    def test_weekend_fetch_days(self):
        friday = __import__("datetime").datetime(2026, 12, 4, 14, 30, tzinfo=WARSAW)
        saturday = __import__("datetime").datetime(2026, 12, 5, 14, 30, tzinfo=WARSAW)
        sunday = __import__("datetime").datetime(2026, 12, 6, 14, 30, tzinfo=WARSAW)
        self.assertEqual(target_day_for(friday), date(2026, 12, 5))
        self.assertEqual(target_day_for(saturday), date(2026, 12, 6))
        self.assertIsNone(target_day_for(sunday))


if __name__ == "__main__":
    unittest.main()
