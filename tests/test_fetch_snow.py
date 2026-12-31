import json
import unittest
from unittest.mock import patch
from datetime import datetime
from zoneinfo import ZoneInfo

import fetch_snow as snow


class BulletinTests(unittest.TestCase):
    def test_daytime_zero_lifts_suppresses_score_without_claiming_closure(self):
        instant = datetime.fromisoformat("2026-12-30T12:00:00-08:00")
        snapshot = {
            "sections": {"operations": {"collected_at": instant.isoformat()}},
            "operations": {"lifts": [{"name": str(i), "status": "Closed"} for i in range(12)]},
            "jerry": {"memory": {"2026-12-30": {"recap": {"closed": True}}}},
        }
        result = snow.build_jerry(snapshot, instant)
        self.assertIn("error", result["days"][0])
        self.assertNotIn("closed", result["days"][0])
        self.assertNotIn("recap", result["memory"]["2026-12-30"])

    def test_only_official_alert_text(self):
        banner = '<h3 class="alert-content"><span>Palisades &amp; Alpine<br> closed. <a href="#">Learn More</a></span></h3>'
        self.assertEqual(snow.parse_bulletin("Other closure" + banner + "Village"), "Palisades & Alpine closed.")
        self.assertEqual(snow.parse_bulletin("<h3>All lifts closed</h3>"), "")


class SnowbaseTests(unittest.TestCase):
    def test_resort_base_depths_preserve_missing_summit(self):
        feed = {
            "Resorts": [{
                "Name": "Palisades Tahoe",
                "LastUpdate": "2026-12-24T12:12:24-0800",
                "SnowReport": {"LastUpdate": "2026-12-24T11:23:18-0800"},
                "BaseArea": {"Name": "Palisades Base, el. 6200'", "BaseIn": "31"},
                "MidMountainArea": {"Name": "Palisades Mid-Mountain, el. 8000'", "BaseIn": "40"},
                "SummitArea": {"Name": "Palisades Siberia Crest, el. 8700'", "BaseIn": "--", "BaseCm": "0"},
            }]
        }
        result = snow.parse_snowbase(feed)
        self.assertEqual([x["inches"] for x in result["readings"]], [31.0, 40.0, None])
        self.assertEqual([x["elevation_ft"] for x in result["readings"]], [6200, 8000, 8700])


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

class UpdateTests(unittest.TestCase):
    def test_tahoe_only(self):
        self.assertFalse(snow.near_tahoe("I-80", {"locationName":"Alta","nearbyPlace":"Truckee"}))
        self.assertFalse(snow.near_tahoe("I-80", {"latitude":39.2,"longitude":-120.8}))
        self.assertTrue(snow.near_tahoe("SR-89", {"latitude":39.19,"longitude":-120.2}))
    def test_missing_forecast_hours_not_zero(self):
        from datetime import timezone
        start = datetime(2026,12,24,tzinfo=timezone.utc)
        self.assertIsNone(snow.window_sum({start:0}, start, 2))
        self.assertEqual(snow.window_sum({start:0}, start, 1),0)
    def test_snowfall_units(self):
        now = datetime(2026,12,24,12,tzinfo=ZoneInfo("America/Los_Angeles"))
        payload = {"timezone":"GMT","hourly_units":{"snowfall":"cm"},"hourly":{"time":["2026-12-24T20:00"],"snowfall":[2.54]}}
        result = snow.parse_open_meteo(payload,now)
        self.assertAlmostEqual(list(result["hourly"].values())[0],1)
        self.assertIsNone(result["past24"])
    def test_season_csv(self):
        result = snow.parse_snotel_csv("# header\nDate,Depth\n2026-12-23,32\n2026-12-24,\n", "2026-10-01","2026-12-24")
        self.assertEqual(result,[{"date":"2026-12-23","inches":32.0}])
    def test_schedule(self):
        from datetime import timezone, timedelta
        now = datetime.now(timezone.utc)
        meta = {"weather":{"collected_at":(now-timedelta(minutes=5)).isoformat()}}
        self.assertFalse(snow.due(meta,"weather",now))
        self.assertTrue(snow.due(meta,"weather",now,True))
    def test_active_closure(self):
        point={"beginRoute":"I-80","beginLatitude":"39.32","beginLongitude":"-120.31","beginLocationName":"Donner Summit"}
        row={"index":"A","location":{"begin":point},"closure":{"typeOfClosure":"Full","facility":"Mainline","code1097":{"isCode1097":"true"},"code1098":{"isCode1098":"false"},"code1022":{"isCode1022":"false"}}}
        self.assertEqual(len(snow.parse_closures({"data":[{"lcs":row}]})["I-80"]),1)
        row["closure"]["code1098"]["isCode1098"]="true"
        self.assertEqual(snow.parse_closures({"data":[{"lcs":row}]})["I-80"],[])
