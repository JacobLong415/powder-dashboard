import json
import unittest
from unittest.mock import patch
from datetime import date, datetime
from zoneinfo import ZoneInfo

import fetch_snow as snow


class SnowbaseTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 24, 12, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
        self.feed = {
            "Resorts": [{
                "Name": "Palisades Tahoe",
                "LastUpdate": "2026-12-24T11:50:00-0800",
                "SnowReport": {
                    "LastUpdate": "2026-12-24T11:23:18-0800",
                    "BaseArea": {"Name": "Palisades Base, el. 6200'", "BaseIn": "31"},
                    "MidMountainArea": {"Name": "Palisades Mid-Mountain, el. 8000'", "BaseIn": "40"},
                    "SummitArea": {"Name": "Palisades Siberia Crest, el. 8700'", "BaseIn": "--", "BaseCm": "0"},
                },
            }]
        }
        self.csv = """# SNOTEL 784: Palisades Tahoe, CA
Date,Snow Depth (in) Start of Day Values
2026-12-20,25
2026-12-23,40
2026-12-24,39
2026-12-25,99
"""

    def test_resort_base_depths_preserve_missing_summit(self):
        result = snow.parse_snowbase(self.feed)
        self.assertEqual([x["inches"] for x in result["readings"]], [31.0, 40.0, None])
        self.assertEqual([x["elevation_ft"] for x in result["readings"]], [6200, 8000, 8700])
        self.assertEqual(result["readings"][0]["updated"], "2026-12-24T11:23:18-0800")

    def test_legacy_root_layout_is_still_accepted(self):
        resort = self.feed["Resorts"][0]
        resort["BaseArea"] = resort["SnowReport"].pop("BaseArea")
        self.assertEqual(snow.parse_snowbase(self.feed)["readings"][0]["inches"], 31.0)

    def test_missing_depth_is_not_zero_or_range(self):
        for value in ("--", "31 - 40", -1, float("nan"), True, None):
            self.assertIsNone(snow.depth_inches(value))
        self.assertEqual(snow.depth_inches("0"), 0.0)

    def test_usda_latest_daily_inch_measurement(self):
        result = snow.parse_usda_snow_depth(self.csv, self.now.date())
        self.assertEqual(result["inches"], 39.0)
        self.assertEqual(result["updated"], "2026-12-24")
        self.assertEqual(result["elevation_ft"], 8010)
        self.assertTrue(result["daily_observation"])
        self.assertIn("USDA", result["source"])

    def test_usda_stale_missing_or_wrong_station(self):
        self.assertIsNone(snow.parse_usda_snow_depth(self.csv, date(2026, 12, 28)))
        with self.assertRaises(ValueError):
            snow.parse_usda_snow_depth(self.csv.replace("784", "123"), self.now.date())
        with self.assertRaises(ValueError):
            snow.parse_usda_snow_depth(self.csv.replace("Snow Depth (in)", "Snow Water Equivalent (in)"), self.now.date())

    def test_fresh_resort_is_preferred(self):
        with patch.object(snow, "get_json", return_value=self.feed), patch.object(snow, "fetch_usda_snow_depth") as usda:
            result, errors = snow.fetch_snowbase(self.now)
            self.assertEqual(result["readings"][1]["inches"], 40.0)
            self.assertEqual(errors, {})
            usda.assert_not_called()

    def test_usda_fallback_fills_only_upper(self):
        self.feed["Resorts"][0]["SnowReport"]["MidMountainArea"]["BaseIn"] = "--"
        fallback = snow.parse_usda_snow_depth(self.csv, self.now.date())
        with patch.object(snow, "get_json", return_value=self.feed), patch.object(snow, "fetch_usda_snow_depth", return_value=fallback):
            result, errors = snow.fetch_snowbase(self.now)
            self.assertEqual([x["inches"] for x in result["readings"]], [31.0, 39.0, None])
            self.assertEqual(result["readings"][1]["elevation_ft"], 8010)
            self.assertEqual(result["readings"][1]["updated"], "2026-12-24")
            self.assertEqual(errors, {})

    def test_old_resort_upper_uses_recent_usda_when_available(self):
        self.feed["Resorts"][0]["SnowReport"]["LastUpdate"] = "2026-12-20T11:00:00-0800"
        fallback = snow.parse_usda_snow_depth(self.csv, self.now.date())
        with patch.object(snow, "get_json", return_value=self.feed), patch.object(snow, "fetch_usda_snow_depth", return_value=fallback):
            result, errors = snow.fetch_snowbase(self.now)
            self.assertEqual([x["inches"] for x in result["readings"]], [31.0, 39.0, None])
            self.assertEqual(result["readings"][0]["updated"], "2026-12-20T11:00:00-0800")
            self.assertEqual(errors, {})

    def test_resort_outage_does_not_invent_other_elevations(self):
        fallback = snow.parse_usda_snow_depth(self.csv, self.now.date())
        with patch.object(snow, "get_json", side_effect=RuntimeError("outage")), patch.object(snow, "fetch_usda_snow_depth", return_value=fallback):
            result, errors = snow.fetch_snowbase(self.now)
            self.assertEqual([x["inches"] for x in result["readings"]], [None, 39.0, None])
            self.assertIn("snowbase_resort", errors)

    def test_both_feeds_fail_cleanly(self):
        with patch.object(snow, "get_json", side_effect=RuntimeError("outage")), patch.object(snow, "fetch_usda_snow_depth", side_effect=RuntimeError("outage")):
            result, errors = snow.fetch_snowbase(self.now)
            self.assertIsNone(result)
            self.assertIn("snowbase", errors)
            self.assertIn("snowbase_usda", errors)


class RoadTests(unittest.TestCase):
    def make_cc(self, route, county, code, place="Donner Summit"):
        return {
            "cc": {
                "recordTimestamp": {"recordDate": "2026-12-24", "recordTime": "11:54:02"},
                "location": {"route": route, "county": county, "locationName": place, "nearbyPlace": "Truckee"},
                "inService": "true",
                "statusData": {"status": code, "statusDescription": f"{code} is active"},
            }
        }

    def test_worst_active_status_drives_route_meter(self):
        feed = {"data": [
            self.make_cc("I-80", "Placer", "R-0", "Cisco Grove"),
            self.make_cc("I-80", "Nevada", "R-2", "Donner Summit"),
            self.make_cc("SR-89", "Placer", "W", "Tahoe City"),
        ]}
        routes = snow.parse_chain_controls(feed)["routes"]
        self.assertEqual(routes["I-80"]["level"], 4)
        self.assertEqual(routes["I-80"]["code"], "R-2")
        self.assertEqual(routes["SR-89"]["level"], 2)

    def test_missing_chain_control_is_unverified_not_perfect(self):
        routes = snow.parse_chain_controls({"data": []})["routes"]
        self.assertIsNone(routes["I-80"]["level"])
        self.assertEqual(routes["I-80"]["title"], "Conditions Unverified")

    def test_route_county_filter_excludes_distant_county(self):
        routes = snow.parse_chain_controls({"data": [
            self.make_cc("I-80", "Butte", "R-3", "Far away")
        ]})["routes"]
        self.assertIsNone(routes["I-80"]["level"])


class OperationsTests(unittest.TestCase):
    def test_rendered_report_preserves_statuses_and_zones(self):
        payload = {
            "lifts": [
                {"name":"Headwall Express","area":"Palisades Peak","status":"Wind Closure","hours":"9 AM–4 PM"},
                {"name":"Summit Express","area":"Summit Peak","status":"Windy Conditions"},
            ],
            "trails": [
                {"name":"Example Run","area":"Palisades Peak","status":"Open","groomed":True},
                {"name":"Example Run","area":"Summit Peak","status":"Closed","groomed":False},
                {"name":"Bad row","area":None,"status":"Open"},
            ],
            "groomingLegend":True, "updated":"Updated 4 minutes ago",
        }
        result = snow.parse_rendered_report(payload)
        self.assertEqual(result["counts"], {"lifts":2,"trails":2})
        self.assertEqual(result["lifts"][0]["status"], "Wind Closure")
        self.assertEqual(result["zones"][0]["trails"][0]["grooming"], "Groomed")
        self.assertEqual(result["zones"][1]["trails"][0]["grooming"], "No grooming mark")
        self.assertIn("trails_partial", result["errors"])

    def test_unknown_grooming_when_legend_missing(self):
        result = snow.parse_rendered_report({"trails":[
            {"name":"Example","area":"Palisades Peak","status":"Open","groomed":False}
        ]})
        self.assertEqual(result["zones"][0]["trails"][0]["grooming"], "Unknown")
        self.assertIn("grooming_status", result["errors"])
        self.assertIn("lifts_status", result["errors"])

    def test_failure_keeps_other_dashboard_feeds_available(self):
        with patch.object(snow, "collect_rendered_report", side_effect=RuntimeError("Network failure")):
            operations, errors = snow.fetch_operations()
        self.assertEqual(operations["counts"], {"lifts":0,"trails":0})
        self.assertIn("Network failure", errors["lift_status"])
        self.assertIn("Network failure", errors["trail_status"])

    def test_browser_extracts_rendered_markup(self):
        # Synthetic HTML matching the independently observed DOM structure.
        # These are test examples, not current resort conditions.
        import os
        try:
            from playwright.sync_api import sync_playwright, Error
        except ImportError:
            self.skipTest("Playwright is not installed")
        with sync_playwright() as pw:
            try:
                browser = pw.chromium.launch()
            except Error:
                if os.environ.get("REQUIRE_REPORT_BROWSER") == "1":
                    raise
                self.skipTest("Playwright Chromium is not installed in this environment")
            try:
                page = browser.new_page()
                page.set_content("""
                <section class="TitleWidget_container__abc"><p>Updated 4 minutes ago</p></section>
                <section id="lifts"><div id="palisades-peak-section"><h3>Palisades Peak</h3>
                <li class="Lift_lift__123"><p class="Lift_name__abc">Example lift</p>
                <p class="Lift_status__xyz">Wind Closure</p><p class="Lift_timing__abc">9 AM–4 PM</p></li>
                </div></section>
                <section id="trail-7"><div id="summit-peak-section"><h3>Summit Peak</h3>
                <li class="TrailWidget_trail__456"><p class="TrailWidget_name__abc">Sample run</p>
                <i class="fa-kit fa-grooming-light"></i><p class="TrailWidget_status__abc">Open</p></li>
                <li class="TrailWidget_trail__456"><p class="TrailWidget_name__abc">Sample closed run</p>
                <p class="TrailWidget_status__abc">Closed</p></li></div></section>
                <li class="Legend_legendItem__abc"><i class="fa-grooming-light"></i></li>
                """)
                result = snow.parse_rendered_report(page.evaluate(snow.REPORT_EXTRACT_JS))
                self.assertEqual(result["counts"], {"lifts":1,"trails":2})
                self.assertEqual(result["lifts"][0]["status"], "Wind Closure")
                self.assertEqual(result["zones"][0]["name"], "Summit Peak")
                self.assertEqual([r["grooming"] for r in result["zones"][0]["trails"]],
                                 ["Groomed","No grooming mark"])
                self.assertEqual(result["errors"], {})
            finally:
                browser.close()

    def test_build_keeps_missing_sources_null(self):
        now = datetime(2026, 12, 24, 12, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
        data = snow.build({}, {}, now)
        self.assertIsNone(data["past24"])
        self.assertIsNone(data["windows"]["next24"]["inches"])
        self.assertEqual(data["operations"]["lifts"], [])


if __name__ == "__main__":
    unittest.main()
