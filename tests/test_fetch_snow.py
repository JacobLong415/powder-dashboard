import json
import unittest
from unittest.mock import patch
from datetime import datetime
from zoneinfo import ZoneInfo

import fetch_snow as snow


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
    def test_liftie_payload(self):
        payload = {
            "name": "Palisades",
            "lifts": {
                "status": {
                    "Aerial Tram": "open",
                    "Headwall Express": "hold",
                    "Emigrant": "closed",
                    "KT-22": "scheduled",
                },
                "stats": {"open": 1, "closed": 1},
            },
        }
        lifts = snow.parse_liftie(payload, "Palisades")
        self.assertEqual(len(lifts), 4)
        self.assertTrue(all(lift["area"] == "Palisades" for lift in lifts))
        by_name = {lift["name"]: lift["status"] for lift in lifts}
        self.assertEqual(by_name["Aerial Tram"], "open")
        self.assertEqual(by_name["Headwall Express"], "hold")
        self.assertEqual(by_name["Emigrant"], "closed")
        self.assertEqual(by_name["KT-22"], "scheduled")

    def test_liftie_list_payload_remains_supported(self):
        payload = {"lifts": [{"name": "Aerial Tram", "status": "open"}]}
        lifts = snow.parse_liftie(payload, "Palisades")
        self.assertEqual(lifts, [{"name": "Aerial Tram", "status": "open", "area": "Palisades", "hours": None}])

    def test_embedded_official_trail_payload_groups_by_mountain_area(self):
        payload = {
            "MountainAreas": [{
                "Name": "Palisades Peak",
                "Trails": [
                    {"Name": "Siberia Bowl", "StatusEnglish": "Open", "Grooming": "Yes"},
                    {"Name": "Bullet", "StatusEnglish": "Closed", "Grooming": "No"},
                ],
            }]
        }
        html = '<html><script type="application/json">' + json.dumps(payload) + '</script></html>'
        parsed = snow.parse_official_report_payloads(snow.find_embedded_json(html))
        self.assertEqual(len(parsed["zones"]), 1)
        self.assertEqual(parsed["zones"][0]["name"], "Palisades Peak")
        trail_map = {x["name"]: x for x in parsed["zones"][0]["trails"]}
        self.assertEqual(trail_map["Siberia Bowl"]["grooming"], "Groomed")
        self.assertEqual(trail_map["Bullet"]["grooming"], "Not groomed")
        self.assertEqual(trail_map["Bullet"]["status"], "Closed")

    def test_fetch_operations_collects_both_lift_networks(self):
        def fake_get_json(url):
            if url.endswith("/palisades"):
                return {"lifts": {"status": {"Headwall Express": "hold"}}}
            if url.endswith("/alpine"):
                return {"lifts": {"status": {"Summit Express": "open"}}}
            raise AssertionError(url)

        page_payload = {"MountainAreas": [{"Name": "Palisades Peak", "Trails": [
            {"Name": "Siberia Bowl", "StatusEnglish": "Open", "Grooming": "Yes"}
        ]}]}
        html = '<script type="application/json">' + json.dumps(page_payload) + '</script>'
        with patch.object(snow, "get_json", side_effect=fake_get_json), patch.object(snow, "get_text", return_value=html):
            operations, errors = snow.fetch_operations()

        self.assertEqual({lift["area"] for lift in operations["lifts"]}, {"Palisades", "Alpine Meadows"})
        self.assertEqual(operations["counts"]["lifts"], 2)
        self.assertEqual(operations["counts"]["trails"], 1)
        self.assertEqual(operations["liftie_attribution"], "Lift status provided by Liftie")
        self.assertNotIn("trail_status", errors)

    def test_build_keeps_missing_sources_null(self):
        now = datetime(2026, 12, 24, 12, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
        data = snow.build({}, {}, now)
        self.assertIsNone(data["past24"])
        self.assertIsNone(data["windows"]["next24"]["inches"])
        self.assertEqual(data["operations"]["lifts"], [])


if __name__ == "__main__":
    unittest.main()
