"""Tests for the website lookup (webfind.py) and the two database builders. No network: the builders
read tiny generated files and the live Overpass API is replaced by canned data.

Run from the repo root:  python -m unittest discover -s tests -v
"""
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import webfind  # noqa: E402

try:
    import osmium
except ImportError:   # only the OpenStreetMap build step needs it
    osmium = None
try:
    import duckdb
except ImportError:   # only the Overture build step needs it
    duckdb = None


class NameMatching(unittest.TestCase):
    def test_legal_suffix_and_punctuation_are_ignored(self):
        self.assertEqual(webfind.match_level("ACME SERVICES LTD", "Acme"), "exact")
        self.assertEqual(webfind.match_level("SMITH & SONS LIMITED", "Smith and Sons"), "exact")
        self.assertEqual(webfind.match_level("JOE'S CAFE LTD", "Joes Café"), "exact")

    def test_partial_overlap_is_only_likely(self):
        self.assertEqual(webfind.match_level("BRIGHT FUTURES NURSERY LTD", "Bright Futures"), "likely")
        self.assertEqual(webfind.match_level("HARRISON-LEE LTD", "Harrison Lee"), "exact")
        self.assertEqual(webfind.match_level("BARKERSTONE LTD", "Barkerstone Plumbing"), "likely")

    def test_short_single_word_inside_longer_name_is_not_a_match(self):
        self.assertIsNone(webfind.match_level("BOB LTD", "Bob Bakery Cardiff"))   # "Bob" is far too generic

    def test_unrelated_names_do_not_match(self):
        self.assertIsNone(webfind.match_level("ACME LTD", "Zenith Dental"))
        self.assertIsNone(webfind.match_level("", "Zenith Dental"))
        self.assertIsNone(webfind.match_level("ACME LTD", None))

    def test_name_made_only_of_stop_words_still_compares(self):
        self.assertEqual(webfind.match_level("THE COMPANY LIMITED", "The Company"), "exact")


class UrlCleaning(unittest.TestCase):
    def test_accepts_normal_values(self):
        self.assertEqual(webfind.clean_url("https://www.acme.co.uk/contact"), "https://www.acme.co.uk/contact")
        self.assertEqual(webfind.clean_url("acme.co.uk"), "https://acme.co.uk")
        self.assertEqual(webfind.clean_url("http://acme.com; http://other.com"), "http://acme.com")

    def test_rejects_unsafe_or_malformed_values(self):
        for bad in ["javascript:alert(1)", "data:text/html,<b>x</b>", "ftp://acme.com", "not a url", "", None,
                    "https://localhost", "https://", "https://[::1", "//evil", "mailto:a@b.com",
                    "https://trusted.com@evil.com"]:
            self.assertIsNone(webfind.clean_url(bad), bad)


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def overpass(*elements):
    return FakeResponse(json.dumps({"elements": list(elements)}).encode())


class LiveTier(unittest.TestCase):
    def setUp(self):
        webfind._overpass_cached.cache_clear()
        webfind._down_until = webfind._last_live = 0.0
        for patcher in (mock.patch.object(webfind, "MIN_GAP_S", 0.0), mock.patch.object(webfind, "LIVE_OSM", True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(lambda: setattr(webfind, "_down_until", 0.0))

    def test_parses_places_and_drops_unusable_ones(self):
        data = overpass(
            {"type": "node", "id": 1, "tags": {"name": "Acme Plumbing", "website": "acme-plumbing.co.uk"}},
            {"type": "way", "id": 2, "tags": {"name": "Evil", "website": "javascript:alert(1)"}},
            {"type": "node", "id": 3, "tags": {"website": "https://no-name.example.com"}},
            {"type": "node", "id": 4, "tags": {"name": "Cafe", "brand": "Costa", "contact:website": "https://costa.co.uk"}},
        )
        with mock.patch.object(webfind.urllib.request, "urlopen", return_value=data) as op:
            places = webfind._overpass(53.3, -1.5)
        self.assertEqual([p["url"] for p in places], ["https://acme-plumbing.co.uk", "https://costa.co.uk"])
        self.assertEqual(places[1]["names"], ("Cafe", "Costa"))
        self.assertEqual((places[0]["source"], places[0]["ref"]), ("overpass", "https://www.openstreetmap.org/node/1"))
        sent = op.call_args[0][0]
        self.assertIn(b"around%3A120%2C53.3%2C-1.5", sent.data)   # only coordinates and tags are sent
        self.assertNotIn(b"Acme", sent.data)
        self.assertEqual(sent.get_header("User-agent"), webfind.USER_AGENT)

    def test_find_websites_live_tier(self):
        data = overpass({"type": "node", "id": 1, "tags": {"name": "Acme", "website": "acme.co.uk"}})
        with mock.patch.object(webfind.urllib.request, "urlopen", return_value=data):
            found, sources = webfind.find_websites({"1": "ACME LTD", "2": "ZENITH LTD"}, 53.3, -1.5, tier="live")
        self.assertEqual(sources, ["overpass"])
        self.assertEqual(found["1"]["source"], "overpass")
        self.assertNotIn("2", found)

    def test_network_failure_is_unavailable_and_not_cached(self):
        with mock.patch.object(webfind.urllib.request, "urlopen", side_effect=urllib.error.URLError("down")):
            with self.assertRaises(webfind.Unavailable):
                webfind.find_websites({"1": "X"}, 53.3, -1.5, tier="live")
        webfind._down_until = 0.0   # pretend the back-off has passed
        with mock.patch.object(webfind.urllib.request, "urlopen", return_value=overpass()):
            self.assertEqual(webfind.find_websites({"1": "X"}, 53.3, -1.5, tier="live"), ({}, ["overpass"]))

    def test_backs_off_after_a_failure_instead_of_hammering_the_server(self):
        with mock.patch.object(webfind.urllib.request, "urlopen", side_effect=urllib.error.URLError("busy")) as op:
            for _ in range(3):
                with self.assertRaises(webfind.Unavailable):
                    webfind.find_websites({"1": "X"}, 53.3, -1.5, tier="live")
        self.assertEqual(op.call_count, 1)   # the second and third calls never left the machine

    def test_http_error_and_bad_json_are_unavailable(self):
        err = urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)
        with mock.patch.object(webfind.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(webfind.Unavailable):
                webfind._overpass(1.0, 1.0)
        webfind._down_until = 0.0
        with mock.patch.object(webfind.urllib.request, "urlopen", return_value=FakeResponse(b"<html>busy</html>")):
            with self.assertRaises(webfind.Unavailable):
                webfind._overpass(2.0, 2.0)

    def test_can_be_switched_off(self):
        with mock.patch.object(webfind, "LIVE_OSM", False), \
                mock.patch.object(webfind.urllib.request, "urlopen", side_effect=AssertionError("no network")):
            with self.assertRaises(webfind.Unavailable):
                webfind.find_websites({"1": "X"}, 53.3, -1.5, tier="live")


@unittest.skipUnless(osmium and duckdb, "needs pyosmium and duckdb to build the tiny test databases")
class LocalTiers(unittest.TestCase):
    """Both builders on tiny generated inputs, then lookups across the two databases."""

    @classmethod
    def setUpClass(cls):
        import build_osm_web
        import build_overture_web
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        t = cls.tmp.name
        cls.paths = {"osm": os.path.join(t, "osm_web.db"), "overture": os.path.join(t, "overture_web.db")}

        # OpenStreetMap: points, one way, and several traps
        pbf = os.path.join(t, "tiny.osm.pbf")
        M = osmium.osm.mutable
        w = osmium.SimpleWriter(pbf)
        here = (-1.47, 53.38)
        w.add_node(M.Node(id=1, location=here, tags={"name": "Acme Plumbing", "website": "acme.co.uk", "addr:postcode": "S17 3GW"}))
        w.add_node(M.Node(id=2, location=(-1.4701, 53.3801), tags={}))
        w.add_node(M.Node(id=3, location=(-1.4702, 53.3802), tags={}))
        w.add_node(M.Node(id=4, location=(-1.40, 53.40), tags={"name": "Far Away Ltd", "url": "http://far.example.org"}))
        w.add_node(M.Node(id=5, location=here, tags={"ref": "no name", "website": "http://noname.example.org"}))
        w.add_node(M.Node(id=6, location=here, tags={"name": "Evil", "website": "javascript:alert(1)"}))
        w.add_node(M.Node(id=7, location=here, tags={"name": "Both Ltd", "website": "https://both-osm.example.org"}))
        w.add_node(M.Node(id=8, location=here, tags={"name": "Bright Futures", "website": "https://bright-osm.example.org"}))
        w.add_node(M.Node(id=9, location=(-1.0, 53.5), tags={"name": "Postcode Only Ltd", "website": "https://pc-osm.example.org",
                                                              "addr:postcode": "s173gw"}))
        w.add_way(M.Way(id=10, nodes=[2, 3, 2], tags={"name": "Way Cafe", "contact:website": "https://waycafe.co.uk"}))
        w.close()
        with mock.patch.object(sys, "argv", ["build_osm_web.py", pbf, "--out", cls.paths["osm"]]), \
                mock.patch("sys.stdout", io.StringIO()):
            build_osm_web.main()

        # Overture: same area, with a closed place and an Irish one that must be dropped
        pq = os.path.join(t, "tiny.parquet").replace("\\", "/")
        box = lambda x, y: f"{{'xmin': {x}, 'xmax': {x}, 'ymin': {y}, 'ymax': {y}}}"
        rows = [
            ("Both Ltd", None, "['both-overture.example.org']", "NULL", "GB", "open", box(-1.47, 53.38)),
            ("Bright Futures Nursery", None, "['bright-overture.example.org']", "NULL", "GB", "open", box(-1.4701, 53.3801)),
            ("Overture Only Shop", "Ovs", "['overture-only.example.com']", "NULL", "GB", "open", box(-1.47, 53.38)),
            ("Postcode Match Co", None, "['pc-overture.example.com']", "'S17 3GW'", "GB", "open", box(-1.40, 53.45)),
            ("Shut Shop", None, "['shut.example.com']", "NULL", "GB", "permanently_closed", box(-1.47, 53.38)),
            ("Dublin Pub", None, "['pub.example.ie']", "NULL", "IE", "open", box(-6.2, 53.35)),
        ]
        values = ",".join(
            f"({{'primary': '{n}'}}, {{'names': {{'primary': {repr(b) if b else 'NULL::VARCHAR'}}}}}, {w}::VARCHAR[], "
            f"[{{'postcode': {p}::VARCHAR, 'country': '{c}'}}], '{s}', {bb})" for n, b, w, p, c, s, bb in rows)
        duckdb.connect().execute(f"COPY (SELECT * FROM (VALUES {values}) v(names, brand, websites, addresses, operating_status, bbox)) "
                                 f"TO '{pq}' (FORMAT parquet)")
        with mock.patch.object(sys, "argv", ["build_overture_web.py", "--source", pq, "--out", cls.paths["overture"]]), \
                mock.patch("sys.stdout", io.StringIO()):
            build_overture_web.main()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        patcher = mock.patch.dict(webfind.DB_PATHS, self.paths)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(webfind.close_local)   # Windows will not delete a database that is still open
        self.addCleanup(webfind._overpass_cached.cache_clear)

    COMPANIES = {"1": "BOTH LTD", "2": "BRIGHT FUTURES NURSERY LTD", "3": "OVERTURE ONLY SHOP LTD", "4": "POSTCODE ONLY LTD",
                 "5": "POSTCODE MATCH CO LTD", "6": "ACME PLUMBING LTD", "7": "ZENITH LTD", "8": "WAY CAFE LTD"}

    def find(self, **kw):
        with mock.patch.object(webfind, "_overpass", side_effect=AssertionError("the local tier must not use the network")):
            return webfind.find_websites(self.COMPANIES, 53.38, -1.47, **kw)

    def test_builders_drop_junk(self):
        info = webfind.info()
        self.assertEqual(info["osm"]["places"], "6")        # Acme, Far Away, Both, Bright, Postcode Only, Way Cafe
        self.assertEqual(info["overture"]["places"], "4")    # the closed and the Irish place are gone
        self.assertEqual(info["osm"]["sources"], "tiny.osm.pbf")
        self.assertTrue(info["live"] in (True, False))

    def test_an_earlier_source_wins_ties_and_a_better_match_wins_across_sources(self):
        found, sources = self.find(postcode="S17 3GW")
        self.assertEqual(sources, ["osm", "overture"])
        self.assertEqual((found["1"]["source"], found["1"]["match"], found["1"]["url"]), ("osm", "exact", "https://both-osm.example.org"))
        # OpenStreetMap only has a partial name ("Bright Futures"); Overture has the full one, so it wins
        self.assertEqual((found["2"]["source"], found["2"]["match"]), ("overture", "exact"))
        self.assertEqual(found["2"]["url"], "https://bright-overture.example.org")

    def test_each_source_contributes_places_the_other_lacks(self):
        found, _ = self.find(postcode="S17 3GW")
        self.assertEqual(found["3"]["source"], "overture")
        self.assertEqual(found["6"]["source"], "osm")
        self.assertEqual(found["6"]["ref"], "https://www.openstreetmap.org/node/1")
        self.assertEqual(found["8"]["url"], "https://waycafe.co.uk")           # a way, stored at its first node
        self.assertEqual(found["8"]["ref"], "https://www.openstreetmap.org/way/10")
        self.assertIsNone(found["3"]["ref"])                                    # Overture has no page to link to
        self.assertNotIn("7", found)

    def test_postcode_match_works_even_when_the_place_is_far_away(self):
        found, _ = self.find(postcode="S17 3GW")
        self.assertEqual(found["4"]["source"], "osm")        # 40 km away, but its addr:postcode matches
        self.assertEqual(found["5"]["source"], "overture")
        found, _ = self.find(postcode=None)                  # without a postcode only distance counts
        self.assertNotIn("4", found)
        self.assertNotIn("5", found)
        found, _ = self.find(postcode="S1 2AB")              # a different postcode matches nothing extra
        self.assertNotIn("4", found)

    def test_distance_limit(self):
        with mock.patch.object(webfind, "_overpass", side_effect=AssertionError("no network")):
            far, _ = webfind.find_websites({"a": "FAR AWAY LTD"}, 53.38, -1.47)   # about 8 km from that place
            near, _ = webfind.find_websites({"a": "FAR AWAY LTD"}, 53.40, -1.40)
        self.assertEqual(far, {})
        self.assertEqual(near["a"]["url"], "http://far.example.org")

    def test_missing_databases_are_skipped_not_fatal(self):
        with mock.patch.dict(webfind.DB_PATHS, {"osm": os.path.join(self.tmp.name, "nope.db"), "overture": self.paths["overture"]}):
            found, sources = webfind.find_websites(self.COMPANIES, 53.38, -1.47, "S17 3GW")
            self.assertEqual(sources, ["overture"])
            self.assertNotIn("6", found)                     # Acme is only in the missing OSM database
            self.assertIsNone(webfind.info()["osm"])
        with mock.patch.dict(webfind.DB_PATHS, {"osm": os.path.join(self.tmp.name, "a.db"), "overture": os.path.join(self.tmp.name, "b.db")}):
            self.assertEqual(webfind.find_websites(self.COMPANIES, 53.38, -1.47, "S17 3GW"), ({}, []))

    def test_an_outdated_database_is_reported_not_crashed_on(self):
        old = os.path.join(self.tmp.name, "old.db")
        db = sqlite3.connect(old)
        db.executescript("CREATE TABLE places (id INTEGER PRIMARY KEY, osm TEXT, lat REAL, lng REAL, url TEXT, names TEXT);"
                         "CREATE VIRTUAL TABLE place_rtree USING rtree(id, min_lat, max_lat, min_lng, max_lng);")
        db.close()
        with mock.patch.dict(webfind.DB_PATHS, {"osm": old}):
            with self.assertRaises(webfind.Unavailable) as cm:
                webfind.find_websites(self.COMPANIES, 53.38, -1.47, "S17 3GW")
        self.assertIn("Rebuild", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
