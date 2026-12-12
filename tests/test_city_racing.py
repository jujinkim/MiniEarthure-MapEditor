"""Synthetic road fitting, fixed geometry, clearance and source ownership."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest

from shapely import LineString, Polygon

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"scripts"))
import city_racing as race


def road(key, xy, width=120, style="street", kind="ground", ends=None):
    points = [[x, 0, z] for x,z in xy]
    return dict(id=key, points=points, widths_cm=[width]*(len(points)-1),
                surfaces=["asphalt"]*(len(points)-1), kind=kind,
                style_id="road/"+style+"/asphalt",
                **dict(zip(("from","to"),ends or (key+"-a",key+"-b"))))


def city(*roads, coordinates=None, **extra):
    notice = dict(adapter="osm-extract-v1", layer_id="test", coordinates=coordinates or {})
    return dict(roads=list(roads), cell_size_cm=12800, bounds=dict(min=[-20000]*2, max=[20000]*2),
                attributions=[dict(notice=json.dumps(notice))], **extra)


def line(r):
    return LineString(list(map(race.xz, r["points"])))


class RaceRoadTests(unittest.TestCase):
    def test_width_is_in_map_units_and_markings_remain_evidence(self):
        rows = [road(str(i), [(0,i*900),(5000,i*900)], width=width, style=kind)
                for i,(kind,width) in enumerate([("street",35),("living_street",125),
                                                ("primary",233),("trunk",650)])]
        rows[0]["markings"] = dict(lanes=1, lane_width_cm=102)
        source = city(*rows)
        saved = deepcopy(source)
        result, report = race.plan(source)
        self.assertEqual(source, saved)
        self.assertEqual([r["widths_cm"] for r in result["roads"]], [[320],[285],[420],[650]])
        self.assertEqual(result["roads"][0]["markings"], rows[0]["markings"])
        self.assertEqual((result,report), race.plan(saved))
        self.assertEqual(len(report["patches"]), 3)
        self.assertLessEqual(len(report["diagnostics"]["metrics"]["cost_cells"]), 16)

    def test_exemptions_use_roles_including_unstyled_decks_and_author_changes(self):
        rows = [road("import-test-"+str(i), [(0,i*600),(1200,i*600)], style=style)
                for i, style in enumerate(["street","bridge","alley","driveway","parking_aisle",
                                           "unpaved","shortcut","street","street"])]
        rows[1]["kind"] = "bridge"
        coordinates = dict(osm_city=dict(source_ids=["way/1"], groups=[
            dict(sources=[0]), dict(sources=[], regional=dict(evidence=dict(ground="context:walking")))]),
            road_overrides=dict(applied=[dict(source_id="way/1")]),
            osm_road_roles=dict(preserve=[rows[7]["id"]], ramp=[rows[8]["id"]]))
        new, report = race.plan(city(*rows, coordinates=coordinates))
        self.assertEqual(new["roads"][:-1], rows[:-1])
        self.assertEqual(new["roads"][-1]["widths_cm"], [380])
        self.assertEqual(len(report["patches"]), 1)

    def test_arc_preserves_tangents_and_places_more_width_in_turn(self):
        r = road("main", [(0,0),(4000,0),(4000,4000)])
        new, report = race.plan(city(r))
        curve = new["roads"][0]
        points = curve["points"]
        self.assertEqual(points[::len(points)-1], r["points"][::2])
        self.assertNotIn(r["points"][1], points)
        self.assertEqual(points[1][2], 0)
        self.assertEqual(points[-2][0], 4000)
        self.assertTrue(line(curve).is_simple)
        self.assertLess(max(race.bend(*points[i:i+3]) for i in range(len(points)-2)), 40)
        self.assertGreater(max(curve["widths_cm"]), 360)
        self.assertEqual(len(points)-1, len(curve["surfaces"]))
        self.assertEqual(len(points)-1, len(curve["widths_cm"]))
        self.assertEqual(report["diagnostics"]["racing_roads"]["counts"]["rounded_bends"], 1)

    def test_corner_does_not_jump_a_crossing_or_change_material_boundary(self):
        r = road("main", [(0,0),(4000,0),(4000,4000)])
        fixed = road("shortcut", [(3900,-200),(3900,300)],style="alley")
        new, _ = race.plan(city(r,fixed))
        self.assertIn(r["points"][1], new["roads"][0]["points"])
        r["surfaces"][1] = "gravel"
        new, _ = race.plan(city(r))
        updated = new["roads"][0]
        boundary = updated["points"].index(r["points"][1])
        self.assertEqual(updated["surfaces"][boundary-1:boundary+1], ["asphalt","gravel"])

    def test_deck_and_approaches_match_across_water_without_changing_grade(self):
        left = road("a", [(-2400,0),(0,0)],ends=("start","west"))
        deck = road("b", [(0,0),(200,0),(1100,0),(2000,0),(2200,0)], kind="bridge", ends=("west","east"))
        deck["points"][2][1] = 95
        right = road("c", [(2200,0),(4600,0)],ends=("east","end"))
        water = dict(polygon=[[510,-900],[1780,-900],[1780,900],[510,900]])
        new, _ = race.plan(city(left,deck,right,water_bodies=[water]))
        a, b, c = new["roads"]
        self.assertEqual(b["points"],deck["points"])
        self.assertEqual(min(b["widths_cm"]),410)
        self.assertEqual(a["widths_cm"][-1], b["widths_cm"][0])
        self.assertEqual(c["widths_cm"][0], b["widths_cm"][-1])
        self.assertEqual(c["widths_cm"][-1],320)

    def test_fork_preserves_first_station_and_width(self):
        deck = road("deck", [(0,0),(3000,0)],width=400,kind="bridge",ends=("west","join"))
        a = road("main", [(3000,0),(5500,0),(9000,0)],ends=("join","east"))
        b = road("arm", [(3000,0),(3000,2800),(3050,5000)],ends=("join","north"))
        doc = city(deck,a,b)
        result, _ = race.plan(doc)
        for before, after in zip(doc["roads"][1:], result["roads"][1:]):
            self.assertEqual(before["points"][:2], after["points"][:2])
            self.assertEqual(before["widths_cm"][0], after["widths_cm"][0])
            self.assertGreater(after["widths_cm"][-1], before["widths_cm"][-1])

    def test_parallel_and_local_pinch_taper(self):
        a = road("a", [(0,0),(8000,0)])
        b = road("b", [(0,300),(8000,300)])
        new, _ = race.plan(city(a,b))
        self.assertLessEqual(sum(max(r["widths_cm"]) for r in new["roads"]), 576)
        pole = dict(asset_id="builtin:signal_h",position=[4100,0,98])
        new, _ = race.plan(city(a,placements=[pole]))
        spans = new["roads"][0]["widths_cm"]
        self.assertEqual(spans[0],320)
        self.assertLessEqual(min(spans),156)
        self.assertGreaterEqual(min(spans),120)
        self.assertLessEqual(max(abs(a-b) for a,b in zip(spans,spans[1:])),70)

    def test_long_painted_curve_uses_fewer_samples_before_losing_markings(self):
        r = road("long", [(i*1300, (i%2)*350) for i in range(14)])
        r["markings"] = dict(lanes=2, lane_width_cm=105, center_line=True)
        doc, report = race.plan(city(r))
        self.assertEqual(report["diagnostics"]["racing_roads"]["counts"]["paint_limited_roads"], 1)
        self.assertEqual(doc["roads"][0]["markings"], r["markings"])
        self.assertFalse(race.paint_pressure(doc["roads"]))
        self.assertGreaterEqual(min(doc["roads"][0]["widths_cm"]), 320)

    def test_cover_budget_only_affects_generated_pavement_fragments(self):
        small = dict(id="regional-cover-small", polygon=[[0,0],[50,0],[50,50],[0,50]],
                     style_id="ground/pavers",surface="concrete")
        large = dict(small, id="regional-cover-large", polygon=[[0,0],[600,0],[600,500],[0,500]])
        tree = dict(small, id="regional-cover-tree", style_id="ground/forest_floor")
        direct = dict(small, id="import-test-paving")
        doc = city(surface_areas=[small,large,tree,direct])
        patches, counts = [], race.Counter()
        self.assertIs(race.limit_cover(doc, patches, counts), doc)
        fitted = race.limit_cover(doc, patches, counts, trigger=20, target=0)
        self.assertEqual(fitted["surface_areas"], [large,tree,direct])
        self.assertEqual(counts["omitted_paving_cm2"], 2500)
        self.assertEqual(patches,[dict(field="surface_areas",id=small["id"],before=small,after=None)])

    def test_setbacks_require_consent_and_cannot_remove_a_building_or_poi(self):
        road1 = road("test",[(0,0),(4000,0)])
        house = dict(id="import-test-1", usage="residential", roof="flat",
                     footprint=[[1010,90],[1500,90],[1500,550],[1010,550]])
        doc = city(road1,buildings=[house])
        before, _ = race.plan(doc)
        self.assertEqual(before["buildings"],[house])
        consent = dict(regional=dict(request=dict(road_conflicts="trim_buildings")))
        new, report = race.plan(city(road1,coordinates=consent,buildings=[house]))
        poly = Polygon(new["buildings"][0]["footprint"])
        self.assertTrue(Polygon(house["footprint"]).covers(poly))
        self.assertGreater(poly.area, .58*Polygon(house["footprint"]).area)
        self.assertGreater(poly.distance(line(road1)), 160)
        self.assertIn("buildings", [p["field"] for p in report["patches"]])
        protected, _ = race.plan(city(road1,coordinates=consent,buildings=[house],pois=[dict(position=[1200,100])]))
        self.assertEqual(protected["buildings"],[house])


if __name__ == "__main__":
    unittest.main()
