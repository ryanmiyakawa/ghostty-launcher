import time
import unittest
from unittest.mock import patch

import codex_usage as usage


def window(pct=31, minutes=10080, reset=None):
    return {"usedPercent": pct, "windowDurationMins": minutes,
            "resetsAt": reset if reset is not None else time.time() + 86400}


class WeeklyUsageTests(unittest.TestCase):
    def test_weekly_in_either_slot(self):
        for slot in ("primary", "secondary"):
            with self.subTest(slot=slot):
                result = usage.normalize_weekly({"rateLimits": {slot: window()}})
                self.assertEqual(result["weekly"]["pct"], 31)
                self.assertTrue(result["weekly"]["resets_at"].endswith('+00:00'))

    def test_prefers_general_codex_bucket(self):
        result = usage.normalize_weekly({
            "rateLimits": {"primary": window(90)},
            "rateLimitsByLimitId": {"codex": {"secondary": window(12)}}})
        self.assertEqual(result["weekly"]["pct"], 12)

    def test_short_and_model_specific_limits_are_not_weekly(self):
        for limits in ({"primary": window(minutes=300)},
                       {"limitId": "codex_other", "primary": window()}):
            self.assertFalse(usage.normalize_weekly({"rateLimits": limits})["available"])

    def test_zero_exhausted_and_invalid_percentages(self):
        for pct in (0, 100):
            self.assertTrue(usage.normalize_weekly({
                "rateLimits": {"primary": window(pct)}})["available"])
        for pct in (None, True, "31", float('nan'), float('inf'), -1, 101):
            self.assertFalse(usage.normalize_weekly({
                "rateLimits": {"primary": window(pct)}})["available"])

    def test_cache_and_failure_retains_marked_last_good(self):
        with patch.object(usage, '_cache', {"available": False}), \
                patch.object(usage, '_next_refresh', 0), \
                patch.object(usage, '_read_limits', return_value={
                    "rateLimits": {"primary": window()}}) as read:
            self.assertFalse(usage.account_usage()["stale"])
            self.assertEqual(usage.account_usage()["weekly"]["pct"], 31)
            self.assertEqual(read.call_count, 1)
            usage._next_refresh = 0
            read.side_effect = TimeoutError()
            result = usage.account_usage()
            self.assertTrue(result["stale"])
            self.assertEqual(result["weekly"]["pct"], 31)

    def test_expired_cached_week_hidden_on_failure(self):
        previous = usage.normalize_weekly({
            "rateLimits": {"primary": window(reset=time.time() - 1)}})
        with patch.object(usage, '_cache', previous), \
                patch.object(usage, '_next_refresh', 0), \
                patch.object(usage, '_read_limits', side_effect=TimeoutError()):
            self.assertFalse(usage.account_usage()["available"])

    def test_missing_login_or_weekly_quota(self):
        with patch.object(usage, '_cache', {"available": False}), \
                patch.object(usage, '_next_refresh', 0), \
                patch.object(usage, '_read_limits', side_effect=RuntimeError()):
            self.assertFalse(usage.account_usage()["available"])
        self.assertFalse(usage.normalize_weekly({})["available"])


if __name__ == '__main__':
    unittest.main()
