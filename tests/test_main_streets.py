"""Synthetic local evidence, protected approaches and source-only names."""
from copy import deepcopy
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest

from shapely import STRtree, box

sys.path[:0] = [str(Path(__file__).resolve().parents[1]/"scripts"/s) for s in ("", "importers")]
import city_racing
import main_streets as streets
import regional_composition


class Local:
    scale = 3

    @staticmethod
    def to_map(x, z):
        return x, z


class StreetDetail(unittest.TestCase):
    def setUp(self):
        self.road = {"id":"import-abc-0", "from":"src-node-3", "to":"src-node-1",
                     "kind":"ground", "points":[[0,0,0], [3000,0,0], [4200,0,0]],
                     "widths_cm":[410,450], "surfaces":["asphalt","concrete"],
                     "style_id":"road/primary/asphalt", "markings":{"lanes":3,"crosswalk_start":False}}
        self.nodes = {3:[0,0,"crossing","traffic_signals","zebra"],
                      2:[1500,60,"","",""], 1:[4200,0,"crossing","unmarked","no"]}
        self.ways = {15:([1,2,3],{"name":"Sample Avenue", "lanes:forward":"2", "lanes:backward":"1"})}
        self.groups = {self.road["id"]:[15]}
        self.doc = dict(roads=[self.road], pois=[])

    def run_detail(self, obstacles=(), pressure=city_racing.paint_pressure):
        return streets.enrich(self.doc, (self.groups, self.ways, self.nodes), Local(), "Synthetic",
                              STRtree(obstacles), pressure)

    def test_tangent_and_width_stations_survive_with_directional_markings(self):
        original = deepcopy(self.doc)
        roads, labels, counts = self.run_detail()
        self.assertEqual(original, self.doc)
        self.assertEqual(self.run_detail(), (roads, labels, counts))
        road = roads[0]
        self.assertEqual(road["points"][-2:], self.road["points"][-2:])
        self.assertEqual(road["points"][1][2], 0)
        self.assertIn([1500,0,60], road["points"])
        self.assertEqual(road["widths_cm"], [410,410,410,410,450])
        self.assertEqual(road["surfaces"], ["asphalt"]*4+["concrete"])
        self.assertEqual(road["markings"]["forward_lanes"], 1)
        self.assertTrue(road["markings"]["crosswalk_start"])
        self.assertFalse(road["markings"].get("crosswalk_end"))
        self.assertEqual(labels[0]["name"], "Sample Avenue")
        self.assertEqual(labels[0]["category"], "street_name")
        self.assertTrue(labels[0]["source"]["source"].endswith("way/15"))
        self.assertEqual(counts["restored_bends"], 1)

    def test_bend_requires_clearance_exact_anchors_and_paint_headroom(self):
        self.assertEqual(self.run_detail([box(1300,230,1800,460)])[0][0]["points"], self.road["points"])
        pressure = lambda roads: {roads[0]["id"]} if len(roads[0]["points"]) > 3 else set()
        self.assertEqual(self.run_detail(pressure=pressure)[0][0]["points"], self.road["points"])
        self.road["points"][0][0] = 3
        self.assertEqual(self.run_detail()[0], self.doc["roads"])
        self.road["points"][0][0] = 0
        self.road["kind"] = "bridge"
        self.assertEqual(self.run_detail()[0], self.doc["roads"])

    def test_conflicting_sources_manual_edits_and_loops(self):
        self.ways[18] = ([1,3], {"name":"Another Street"})
        self.groups[self.road["id"]].append(18)
        self.assertEqual(self.run_detail()[:2], (self.doc["roads"], []))
        self.assertFalse(streets.main_road(self.road, {self.road["id"]:"preserve"}))
        self.assertTrue(streets.main_class("trunk_link"))
        self.assertTrue(streets.main_class("residential", 4))
        self.assertFalse(streets.main_class("residential", 2))
        city = dict(groups=[dict(sources=[0,1])], source_ids=["way/15","node/42"])
        notice = dict(coordinates=dict(osm_city=city), layer_id="abc")
        self.assertEqual(streets.road_sources(notice, {"import-abc-0-loop"}), {"import-abc-0-loop":[15]})

    def test_verified_local_extract_has_no_unrelated_ways(self):
        with tempfile.TemporaryDirectory() as work:
            source = Path(work)/"sample.osm"
            source.write_text('<osm version="0.6"><node id="1" lon="0" lat="0"/>'
                              '<node id="2" lon="1" lat="0"/><node id="3" lon="4" lat="0"/>'
                              '<way id="8"><nd ref="1"/><nd ref="2"/><tag k="name" v="Square"/></way>'
                              '<way id="9"><nd ref="2"/><nd ref="3"/></way></osm>')
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            ways, nodes = streets.read_ways(source, digest, {8})
            self.assertEqual(set(nodes), {1,2})
            self.assertEqual(ways, {8:([1,2], {"name":"Square"})})
            with self.assertRaisesRegex(ValueError, "differs"):
                streets.read_ways(source, "0"*64, {8})

    def test_frontage_keeps_small_areas_and_distant_large_areas(self):
        near, distant, large = box(0,0,10,10), box(3000,0,3010,10), box(5000,0,5100,100)
        protected = STRtree([box(-1500,0,-1400,10)])
        counts = streets.Counter()
        self.assertEqual(regional_composition.frontage_detail([near,distant,large], protected, counts),
                         [near,large])
        self.assertEqual(counts["omitted_cover_cm2"], 100)
