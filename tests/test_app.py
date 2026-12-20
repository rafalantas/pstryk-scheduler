import unittest
from datetime import date
from unittest.mock import patch, Mock

from app import (WARSAW, Notifier, best_window, choose_cheapest, local_day_window, pl, price_frames,
                 summarize_prices, target_day_for)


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


def day_frames(prices):
    """24 hourly frames for 2026-12-21 (Warsaw winter time, UTC+1), starts given in UTC like the API."""
    from datetime import datetime, timezone
    return [{"start": datetime(2026, 12, 21, hour, tzinfo=WARSAW).astimezone(timezone.utc).isoformat(),
             "metrics": {"pricing": {"full_price": price}}} for hour, price in enumerate(prices)]


class DiscordSummaryTests(unittest.TestCase):
    PRICES = [0.90, 0.85, 0.80, 0.78, 0.79, 0.95, 1.10, 1.30, 1.20, 1.00, 0.95, 0.90,
              0.88, 0.87, 0.90, 1.00, 1.20, 1.50, 1.60, 1.55, 1.30, 1.10, 1.00, 0.95]

    def prices(self):
        return price_frames(day_frames(self.PRICES))

    def test_frames_are_converted_to_sorted_local_hours(self):
        prices = self.prices()
        self.assertEqual(len(prices), 24)
        self.assertEqual(prices[0][0].strftime("%H:%M"), "00:00")
        self.assertEqual(prices[3][1], 0.78)

    def test_best_windows(self):
        low = best_window(self.prices(), 3)
        high = best_window(self.prices(), 3, expensive=True)
        self.assertEqual((low[0].strftime("%H:%M"), low[1].strftime("%H:%M")), ("02:00", "05:00"))
        self.assertEqual((high[0].strftime("%H:%M"), high[1].strftime("%H:%M")), ("17:00", "20:00"))

    def test_summary_is_polish_with_comma_decimals(self):
        text = summarize_prices(date(2026, 12, 21), self.prices(), {"hour": "03:00"})
        self.assertIn("poniedzia\u0142ek 21.12.2026", text)
        self.assertIn("Najtaniej 03:00 \u2013 0,78", text)
        self.assertIn("najdro\u017cej 18:00 \u2013 1,60", text)
        self.assertIn("02:00\u201305:00", text)
        self.assertIn("Gniazdko w\u0142\u0105czy si\u0119 o 03:00", text)
        self.assertNotIn("0.78", text)

    def test_summary_without_plan_has_no_socket_line(self):
        self.assertNotIn("Gniazdko", summarize_prices(date(2026, 12, 22), self.prices()))

    def test_invalid_frames_are_skipped(self):
        frames = day_frames(self.PRICES) + [{"start": "bad", "metrics": {}}, {"metrics": {"pricing": {"full_price": None}}}]
        self.assertEqual(len(price_frames(frames)), 24)

    def test_pl_format(self):
        self.assertEqual(pl(0.8192, 2), "0,82")


class NotifierTests(unittest.TestCase):
    def test_disabled_without_https_url_and_sends_nothing(self):
        with patch("app.requests.post") as post:
            self.assertFalse(Notifier("").send("x"))
            self.assertFalse(Notifier("http://insecure").send("x"))
        post.assert_not_called()

    def test_send_posts_json_with_user_agent(self):
        with patch("app.requests.post", return_value=Mock(status_code=204)) as post:
            self.assertTrue(Notifier("https://hook.invalid/a").send("tre\u015b\u0107"))
        _, kwargs = post.call_args
        self.assertEqual(kwargs["json"], {"content": "tre\u015b\u0107"})
        self.assertIn("User-Agent", kwargs["headers"])

    def test_network_error_is_swallowed(self):
        with patch("app.requests.post", side_effect=OSError("down")):
            self.assertFalse(Notifier("https://hook.invalid/a").send("x"))

    def test_alert_prefers_alert_webhook_and_falls_back(self):
        with patch("app.requests.post", return_value=Mock(status_code=204)) as post:
            Notifier("https://hook.invalid/prices", "https://hook.invalid/alerts").alert("x")
            Notifier("https://hook.invalid/prices").alert("x")
        urls = [call.args[0] for call in post.call_args_list]
        self.assertEqual(urls, ["https://hook.invalid/alerts", "https://hook.invalid/prices"])


if __name__ == "__main__":
    unittest.main()
