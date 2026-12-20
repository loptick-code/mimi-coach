from __future__ import annotations

import datetime as dt
import unittest

from app.services import garmin_data
from app.services.garmin_data import GarminDataError, GarminReader


class FakeGarmin:
    """Client garminconnect simulé, sans réseau."""

    def __init__(self):
        self.calls = []

    def get_activities_by_date(self, start, end, activitytype=None, sortorder=None):
        self.calls.append(("get_activities_by_date", start, end))
        return [
            {
                "activityId": 1,
                "activityName": "Padel du soir",
                "activityType": {"typeKey": "padel"},
                "startTimeLocal": "2026-12-18 19:00:00",
                "duration": 5400.0,
                "averageHR": 138,
                "maxHR": 176,
                "calories": 812,
                "hrTimeInZone_3": 1200.0,
            },
            {
                "activityId": 2,
                "activityName": "Footing",
                "activityType": {"typeKey": "running"},
                "startTimeLocal": "2026-12-19 08:00:00",
                "duration": 3000.0,
                "distance": 10000.0,
                "averageSpeed": 3.333,
                "activityTrainingLoad": 95.4,
            },
        ]

    def get_sleep_data(self, cdate):
        if cdate == "2026-12-19":
            raise RuntimeError("API Error 404 - no data")
        return {
            "dailySleepDTO": {
                "sleepTimeSeconds": 27000,
                "deepSleepSeconds": 5400,
                "remSleepSeconds": 6000,
                "sleepScores": {"overall": {"value": 82, "qualifierKey": "GOOD"}},
                "sleepStartTimestampLocal": 1797638400000,
            },
            "avgOvernightHrv": 61.0,
            "restingHeartRate": 48,
            "sleepLevels": [{"level": i} for i in range(500)],
        }

    def get_hrv_data(self, cdate):
        return {"hrvSummary": {"lastNightAvg": 60}, "hrvReadings": list(range(200))}

    def get_activity(self, activity_id):
        return {"activityId": int(activity_id), "activityTypeDTO": {"typeKey": "padel"}, "summaryDTO": {"duration": 3600.0, "averageHR": 140}}

    def get_activity_hr_in_timezones(self, activity_id):
        return [{"zoneNumber": 1, "secsInZone": 100}]

    def delete_activity(self, activity_id):  # ne doit jamais être appelée
        raise AssertionError("écriture interdite")


class GarminDataTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeGarmin()
        self.reader = GarminReader(self.client)

    def test_list_all_sports_and_filter_padel(self):
        start, end = dt.date(2026, 12, 1), dt.date(2026, 12, 20)
        everything = self.reader.list_activities(start, end)
        self.assertEqual(everything["total_matching"], 2)
        self.assertEqual(everything["activities"][0]["type"], "running")
        self.assertEqual(everything["activities"][0]["avg_pace"], "5:00/km")
        self.assertEqual(everything["totals_by_type"]["padel"]["duration_min"], 90.0)
        padel = self.reader.list_activities(start, end, activity_type="Padel")
        self.assertEqual([a["activity_id"] for a in padel["activities"]], [1])
        self.assertEqual(padel["activities"][0]["hr_zones_sec"], {"z3": 1200.0})

    def test_sleep_history_is_partial_tolerant(self):
        result = self.reader.sleep_history(dt.date(2026, 12, 18), dt.date(2026, 12, 19))
        self.assertEqual(result["nights_with_data"], 1)
        self.assertEqual(result["nights"][0]["total_sleep_min"], 450)
        self.assertEqual(result["nights"][0]["sleep_score"], 82)
        self.assertIn("2026-12-19", result["errors"])
        self.assertEqual(result["averages"]["avg_overnight_hrv"], 61.0)

    def test_daily_health_shrinks_timeseries_and_reports_missing_methods(self):
        result = self.reader.daily_health(
            dt.date(2026, 12, 18), dt.date(2026, 12, 18), ["sleep", "hrv", "spo2"]
        )
        day = result["days"]["2026-12-18"]
        self.assertTrue(day["hrv"]["hrvReadings"]["_series_truncated"])
        self.assertEqual(day["sleep_summary"]["deep_min"], 90)
        self.assertIn("spo2", result["errors"]["2026-12-18"])
        full = self.reader.daily_health(dt.date(2026, 12, 18), dt.date(2026, 12, 18), ["hrv"], include_timeseries=True)
        self.assertEqual(len(full["days"]["2026-12-18"]["hrv"]["hrvReadings"]), 200)

    def test_activity_detail_with_overview(self):
        result = self.reader.get_activity("123", ["summary", "hr_zones"])
        self.assertEqual(result["sections"]["overview"]["type"], "padel")
        self.assertEqual(result["sections"]["overview"]["duration_min"], 60.0)
        with self.assertRaises(GarminDataError):
            self.reader.get_activity("abc", ["summary"])

    def test_raw_call_is_read_only(self):
        with self.assertRaises(GarminDataError):
            self.reader.raw_call("delete_activity", ["1"])
        ok = self.reader.raw_call("get_hrv_data", ["2026-12-18"])
        self.assertIsNone(ok["error"])

    def test_validation(self):
        with self.assertRaises(GarminDataError):
            garmin_data.check_range(dt.date(2026, 1, 1), dt.date(2026, 3, 1), 31)
        with self.assertRaises(GarminDataError):
            garmin_data.pick_names(["unknown"], garmin_data.DAILY_METRICS, [], "metrics")
        self.assertEqual(
            garmin_data.pick_names(["all"], garmin_data.PROFILE_SECTIONS, [], "sections"),
            list(garmin_data.PROFILE_SECTIONS),
        )
        with self.assertRaises(GarminDataError):
            self.reader.daily_health(dt.date(2026, 12, 1), dt.date(2026, 12, 31), list(garmin_data.DAILY_METRICS))

    def test_error_messages(self):
        self.assertIn("429", garmin_data.describe_garmin_error(RuntimeError("API Error 429")))
        self.assertIn("Reconnecte", garmin_data.describe_garmin_error(RuntimeError("401 Unauthorized")))


if __name__ == "__main__":
    unittest.main()
