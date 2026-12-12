"""Fit an adopted real-city road graph for racing, in map centimetres.

This is an offline Editor operation. The result contains ordinary v1 roads, so
the same geometry feeds the renderer, barriers, contacts, routing and minimap.
"""
import argparse
from collections import Counter, defaultdict
import heapq
import json
import math
import os
from pathlib import Path
import threading
import time

import shapely
from shapely import LineString, Polygon, STRtree

try:
    import regional, osm_paint, main_streets
    from osm_furniture import SIZES
except ModuleNotFoundError:
    from importers import regional, osm_paint, main_streets
    from importers.osm_furniture import SIZES


# A normal two-way street leaves room for passing even on a 1:8 map.
# Widths include usable shoulders. Existing broader carriageways stay broad.
STREET = 320
FLOORS = {"living_street": 285, "tertiary": 360, "secondary": 390,
          "primary": 420, "trunk": 450, "motorway": 480, "ramp": 380}
NARROW = {"alley", "shortcut", "driveway", "parking_aisle", "unpaved", "preserve"}
DECK = {"bridge", "overpass", "elevated"}
EDGE_RESERVE = 16


def roles(document):
    """Prefer explicit source semantics, including walking decks with vehicle styles."""
    result, trim = {}, False
    for a in document.get("attributions", []):
        try:
            notice = json.loads(a["notice"])
        except (KeyError, TypeError, ValueError):
            continue
        if not isinstance(notice, dict) or notice.get("adapter") != "osm-extract-v1":
            continue
        coordinates = notice["coordinates"]
        city = coordinates.get("osm_city", {})
        if coordinates.get("regional", {}).get("request", {}).get("road_conflicts") == "trim_buildings":
            trim = True
        for role, ids in coordinates.get("osm_road_roles", {}).items():
            result.update(dict.fromkeys(ids, role))
        fixed = {row["source_id"] for row in coordinates.get("road_overrides", {}).get("applied", [])}
        sources = city.get("source_ids", [])
        for i, group in enumerate(regional.receipt_rows(city, "groups")):
            walking = group.get("regional", {}).get("evidence", {}).get("ground") == "context:walking"
            if walking or (fixed and any(sources[int(s)] in fixed for s in group["sources"])):
                key = f"import-{notice['layer_id']}-{i}"
                result[key] = result[key+"-loop"] = "preserve"
        result.update(dict.fromkeys(coordinates.get("osm_pedestrian_roads", []), "preserve"))
    return result, trim


def floor(road, source):
    style = road.get("style_id", "").split("/")
    role = source.get(road["id"], style[1] if len(style) > 1 else "street")
    if role in NARROW or road.get("design"):
        return 0
    width = FLOORS.get(role, STREET)
    if road["kind"] in DECK:
        return max(width, 410)  # allow for two rail faces
    if road["kind"] in {"tunnel", "underpass"}:
        return max(width, 380)
    return width


def xz(p):
    return p[0], p[2]


def setbacks(doc, roads, floors):
    """Fit modest facade cuts only in author-approved trim_buildings maps.

    Quantize and check the actual polygon. Keep each original solid, its base,
    roof and height. Never split a volume or cut courtyards, entrances or POIs.
    """
    lines, radii = [], []
    for r in roads:
        w = floors[r["id"]]
        if not w:
            continue
        for a, b, width in zip(r["points"], r["points"][1:], r["widths_cm"]):
            if width >= w:
                continue
            lines.append([xz(a), xz(b)])
            radii.append(w/2+EDGE_RESERVE+5+(r.get("sidewalk_cm") or 0))
    if not lines:
        return []
    corridors = shapely.buffer(shapely.linestrings(lines), radii, quad_segs=4)
    tree = STRtree(corridors)
    points = STRtree([shapely.Point(p["position"]) for p in doc.get("pois", [])])
    patches = []
    for building in doc.get("buildings", []):
        if (building["usage"] not in {"residential", "commercial", "industrial"}
                or building["roof"] != "flat" or building.get("entrances") or building.get("holes")
                or not building["id"].startswith(("import-", "regional-"))):
            continue
        pieces = [building, *building.get("parts", [])]
        replacements = []
        for part in pieces:
            if part.get("holes") or part.get("entrances"):
                replacements.append(part)
                continue
            poly = Polygon(part["footprint"])
            nearby = tree.query(poly, predicate="intersects")
            if not nearby.size or points.query(poly, predicate="intersects").size:
                replacements.append(part)
                continue
            space = shapely.union_all(corridors[nearby])
            # Where full clearance would erase too much of a building, try
            # a smaller setback. Round inwards to keep touching neighbours apart.
            for rebate in (0, 40, 64):
                mask = space if rebate == 0 else space.buffer(-rebate, join_style="mitre")
                if mask.is_empty or not poly.intersects(mask):
                    break
                cut = poly.difference(mask, grid_size=1)
                if not poly.covers(cut):
                    cut = shapely.set_precision(cut.buffer(-1.1, join_style="mitre"), 1)
                if (cut.geom_type != "Polygon" or cut.is_empty or cut.interiors or not cut.is_valid
                        or cut.area < max(4500, .58*poly.area) or cut.minimum_clearance < 2
                        or len(cut.exterior.coords) > min(len(poly.exterior.coords)+10, 513)
                        or not poly.covers(cut)):
                    continue
                footprint = [[int(x), int(z)] for x,z in list(cut.exterior.coords)[:-1]]
                part = dict(part, footprint=footprint)
                break
            replacements.append(part)
        if replacements != pieces:
            updated = replacements[0].copy()
            if len(pieces) > 1:
                updated["parts"] = replacements[1:]
            patches.append(dict(field="buildings", id=building["id"], before=building, after=updated))
    return patches


def obstacle_index(doc):
    # Bridges cross banks and fences. Tall furniture and buildings constrain all levels.
    solids = []
    for record in doc.get("buildings", []):
        for part in [record, *record.get("parts", [])]:
            solids.append(Polygon(part["footprint"], part.get("holes")))
            solids.extend(Polygon(p) for p in part.get("entrances", []))
    for item in doc.get("placements", []):
        x, y = xz(item["position"])
        hx, hz = SIZES.get(item["asset_id"], (100, 100))
        angle = math.radians(item.get("quarter_turns", 0)*90+item.get("yaw_offset_mdeg", 0)/1000)
        c, s = math.cos(angle), math.sin(angle)
        solids.append(Polygon([(x+c*i-s*j, y+s*i+c*j) for i,j in
                               ((-hx,-hz), (hx,-hz), (hx,hz), (-hx,hz))]))
    ground = solids.copy()
    ground.extend(Polygon(w["polygon"], w.get("islands")) for w in doc.get("water_bodies", []))
    ground.extend(LineString(b["line"]).buffer(b["thickness_cm"]/2) for b in doc.get("barriers", []))
    lo, hi = doc["bounds"]["min"], doc["bounds"]["max"]
    boundary = shapely.box(*lo, *hi).boundary
    return STRtree(ground + [boundary]), STRtree(solids + [boundary])


def bend(a, b, c):
    dx, dz = b[0]-a[0], b[2]-a[2]
    ex, ez = c[0]-b[0], c[2]-b[2]
    return math.degrees(math.atan2(abs(dx*ez-dz*ex), dx*ex+dz*ez))


def round_bend(a, b, c, width, margin, obstacles, lines, owner):
    """Quadratic tangent arc. Leave grades, tight switchbacks and crossings intact."""
    if a[1] != b[1] or b[1] != c[1]:
        return None
    left, right = math.dist(xz(a), xz(b)), math.dist(xz(b), xz(c))
    cut = min(left*.39, right*.39, 1.45*width, 650)
    if cut < max(115, width*.55):
        return None
    # Use small cutbacks where a building occupies the inside of the turn.
    for fraction in (1, .65):
        u, v = cut*fraction/left, cut*fraction/right
        curve = [[round(y + (x-y)*u*(1-t)**2 + (z-y)*v*t**2)
                  for x, y, z in zip(a, b, c)] for t in (0, .25, .5, .75, 1)]
        path = LineString(list(map(xz, curve)))
        if obstacles.query(path, predicate="dwithin", distance=width/2+margin).size:
            continue
        # The swept triangle must contain no other centreline or junction.
        wedge = Polygon([xz(curve[0]), xz(b), xz(curve[-1])])
        if all(i == owner for i in lines.query(wedge, predicate="intersects")):
            return curve
    return None


def profile(r, target, ends, obstacles, lines, owner, locked, detail):
    """Preserve IDs and segment metadata. Spread turn relief along the approach."""
    pts, widths, surfaces = r["points"], r["widths_cm"], r["surfaces"]
    stable = set()
    if r["from"] in locked:
        stable.add(0)
    if r["to"] in locked:
        stable.add(len(widths)-1)
    reserve = (26 if r["kind"] in DECK else EDGE_RESERVE) + (r.get("sidewalk_cm") or 0)
    # Some imported mouths exactly graze a facade. Even sub-centimetre
    # rounding of a new control point can alter the native junction hull.
    if detail == 0 or any(obstacles.query(LineString((xz(a), xz(b))), predicate="dwithin",
                           distance=w/2+4).size for a,b,w in zip(pts, pts[1:], widths)):
        return r.copy(), [max(target, width) for width in widths], 0
    turns = [0]*len(pts)
    curves = {}
    for i in range(1, len(pts)-1):
        a, b, c = pts[i-1:i+2]
        angle = bend(a, b, c)
        if angle < 14:
            continue
        turns[i] = round(min(1, angle/85)*(.24 if r["kind"] in DECK else .20)*target)
        if (i-1 in stable or i in stable or angle > 124 or widths[i-1] != widths[i]
                or surfaces[i-1] != surfaces[i]):
            continue
        curve = round_bend(a, b, c, max(target, widths[i]), reserve, obstacles, lines, owner)
        if curve:
            curves[i] = curve if detail == 2 else curve[::2]
    # A nearby junction stays exactly on its original node, even for short arms.
    points = [pts[0]]
    out_width, out_surface, goals = [], [], []
    for i, (width, surface) in enumerate(zip(widths, surfaces)):
        entry = max(target+turns[i], ends[0] if i == 0 else 0)
        exit_width = max(target+turns[i+1], ends[1] if i+2 == len(pts) else 0)
        dest = curves.get(i+1, [pts[i+1]])
        start, finish = points[-1], dest[0]
        # Sample only where width is changing or a long narrow segment could
        # otherwise be constrained by one local obstruction.
        length = math.dist(xz(start), xz(finish))
        count = 1
        if i not in stable and start[1] == finish[1] and max(entry, exit_width) > width:
            step = (450 if max(entry, exit_width) > target else 800) * (3-detail)
            count = min(24, max(1, int(length / step)))
        for j in range(count):
            p = finish if j+1 == count else [round(x+(y-x)*(j+1)/count) for x,y in zip(start, finish)]
            points.append(p)
            out_width.append(width)
            out_surface.append(surface)
            goals.append(max(width, target, entry-round(.11*length*j/count),
                             exit_width-round(.11*length*(count-1-j)/count)))
        for p in dest[1:]:
            points.append(p)
            out_width.append(width)
            out_surface.append(surface)
            goals.append(max(width, exit_width))
    if len(points) > 65536 or (points != pts and not LineString(list(map(xz, points))).is_simple):
        return r.copy(), [max(target, width) for width in widths], 0
    return dict(r, points=points, widths_cm=out_width, surfaces=out_surface), goals, len(curves)


def approach(arms, floors):
    """Set compatible entry widths on both sides of a deck or two-arm bend."""
    targets = {}
    for ends in arms.values():
        free = [(r, i) for r, i in ends if floors[r["id"]]]
        if len(free) < 2:
            continue
        deck = max((max(floors[r["id"]], r["widths_cm"][i]) for r, i in free
                    if r["kind"] != "ground"), default=0)
        if len(free) == 2:
            (a, i), (b, j) = free
            angle = bend(a["points"][1 if i == 0 else -2], a["points"][i],
                         b["points"][1 if j == 0 else -2])
            flare = round(min(1, angle/85)*64) if angle >= 14 else 0
        else:
            flare = 45
        for r, i in free:
            goal = floors[r["id"]] + flare
            targets[r["id"], i] = max(goal, min(deck, goal+130))
    return targets


def separate_parallel(roads, edges, caps, fixed):
    """Share spare median space between parallel carriageways on the same level."""
    # A preserved alley still takes up space beside a racing street.
    neighbours = roads.copy()
    all_edges = edges.copy()
    for r in fixed:
        for a, b, w in zip(r["points"], r["points"][1:], r["widths_cm"]):
            neighbours.append((r, a, b, w))
            all_edges.append(LineString((xz(a), xz(b))))
    tree = STRtree(all_edges)
    for i, (r, a, b, w) in enumerate(roads):
        if caps[i] == w:
            continue
        dx, dz = b[0]-a[0], b[2]-a[2]
        length = math.hypot(dx, dz)
        for j in tree.query(edges[i], predicate="dwithin", distance=caps[i]+30):
            s, c, d, v = neighbours[j]
            if r is s or r["kind"] != s["kind"]:
                continue
            if r["kind"] != "ground" and abs(a[1]+b[1]-c[1]-d[1]) > 200:
                continue
            ex, ez = d[0]-c[0], d[2]-c[2]
            if abs(dx*ez-dz*ex) > .26*length*math.hypot(ex, ez):
                continue
            # Only sections running alongside each other compete for space.
            p = ((c[0]-a[0])*dx+(c[2]-a[2])*dz)/length
            q = ((d[0]-a[0])*dx+(d[2]-a[2])*dz)/length
            if min(length, max(p,q)) <= max(0, min(p,q)):
                continue
            gap = math.floor(edges[i].distance(all_edges[j])) - 12
            if gap > 0:
                share = gap if j < len(edges) else 2*gap-v
                caps[i] = max(w, min(caps[i], share, 2*gap-v))


def fixed_mouth(group):
    """A fork or side entry on a structure needs both its exact ends and tangent."""
    if not any(r["kind"] != "ground" for r,_ in group) or len(group) < 2:
        return False
    if len(group) > 2:
        return True
    (a, i), (b, j) = group
    return bend(a["points"][1 if i == 0 else -2], a["points"][i],
                b["points"][1 if j == 0 else -2]) > 25


def guard_junctions(entries, ends, arms, caps, limits):
    # A shared apron can extend diagonally up to sqrt(2) times the
    # largest half-width. Include the rail outside a deck's collision edge.
    nodes = []
    for group in arms.values():
        if len(group) < 2:
            continue
        ids = [ends[(r["id"], i)] for r, i in group if (r["id"], i) in ends]
        if not ids:
            continue
        r, i = group[0]
        if fixed_mouth(group):
            for j in ids:
                caps[j] = entries[j][3]
        nodes.append((r["points"][i], ids, any(s["kind"] == "ground" for s,_ in group),
                      any(s["kind"] in DECK for s,_ in group)))
    for i, (r, a, b, _) in enumerate(entries):
        if i and r is entries[i-1][0] and (r["kind"] != "ground" or bend(entries[i-1][1], a, b) > 8):
            nodes.append((a, [i-1, i], r["kind"] == "ground", r["kind"] in DECK))
    for ground, index in zip((True, False), limits):
        group = [(point, ids, deck) for point, ids, at_grade, deck in nodes if ground == at_grade]
        if not group:
            continue
        indices, distances = index.query_nearest(shapely.points([xz(n[0]) for n in group]),
                                                 return_distance=True, all_matches=False)
        for k, distance in zip(indices[0], distances):
            _, ids, deck = group[k]
            cap = math.floor((distance-(26 if deck else 7))*math.sqrt(2))
            for j in ids:
                caps[j] = max(entries[j][3], min(caps[j], cap))


def fit_widths(candidates, fixed, limits, arms, counts):
    entries, edges, caps, links = [], [], [], []
    ends = {}
    lengths = []
    for r, goals in candidates:
        first = len(edges)
        for k, (a, b, old, goal) in enumerate(zip(r["points"], r["points"][1:], r["widths_cm"], goals)):
            idx = len(edges)
            entries.append((r, a, b, old))
            edges.append(LineString((xz(a), xz(b))))
            lengths.append(math.dist(xz(a), xz(b)))
            caps.append(goal)
            links.append([])
            if k:
                # A steep local bottleneck can constrain several adjacent spans.
                step = min(70, round(.065*(lengths[idx-1]+lengths[idx])))
                links[idx-1].append((idx, step))
                links[idx].append((idx-1, step))
        ends[r["id"], 0], ends[r["id"], -1] = first, len(edges)-1
    if not edges:
        return
    for ground, index in zip((True, False), limits):
        ids = [i for i, (r, _, _, w) in enumerate(entries)
               if (r["kind"] == "ground") == ground and caps[i] > w]
        if not ids:
            continue
        indices, distances = index.query_nearest([edges[i] for i in ids],
                                                 return_distance=True, all_matches=False)
        for offset, distance in zip(indices[0], distances):
            i = ids[offset]
            r, _, _, old = entries[i]
            spare = distance - (26 if r["kind"] in DECK else EDGE_RESERVE) - (r.get("sidewalk_cm") or 0)
            caps[i] = max(old, min(caps[i], math.floor(2*spare)))
    separate_parallel(entries, edges, caps, fixed)
    guard_junctions(entries, ends, arms, caps, limits)
    for group in arms.values():
        if len(group) != 2:
            continue
        a, b = [ends.get((r["id"], i)) for r, i in group]
        if a is not None and b is not None:
            links[a].append((b, 0))
            links[b].append((a, 0))
    # Propagate narrow clearances outwards, never below the surveyed width.
    queue = [(width, i) for i, width in enumerate(caps)]
    heapq.heapify(queue)
    while queue:
        width, i = heapq.heappop(queue)
        if caps[i] != width:
            continue
        for j, step in links[i]:
            goal = max(entries[j][3], width+step)
            if goal < caps[j]:
                caps[j] = goal
                heapq.heappush(queue, (goal, j))
    offset = 0
    for r, goals in candidates:
        widths = caps[offset:offset+len(goals)]
        counts["limited_segments"] += sum(a < b for a, b in zip(widths, goals))
        if widths != r["widths_cm"]:
            counts["widened_roads"] += 1
            if r["kind"] in DECK:
                counts["widened_decks"] += 1
        r["widths_cm"] = widths
        offset += len(widths)


def compact(r, original):
    """Drop redundant straight samples without dropping source bend or height stations."""
    fixed = {tuple(p) for p in original["points"]}
    keep = [i for i, p in enumerate(r["points"][:-1])
            if not i or tuple(p) in fixed or r["widths_cm"][i-1] != r["widths_cm"][i]
            or bend(r["points"][i-1], p, r["points"][i+1]) > .5]
    return dict(r, points=[r["points"][i] for i in keep]+[r["points"][-1]],
                widths_cm=[r["widths_cm"][i] for i in keep], surfaces=[r["surfaces"][i] for i in keep])


def limit_cover(doc, patches, counts, trigger=400_000, target=340_000):
    """Bound fragmented raster pavement in dense cities.

    Each polygon adds an ID, style, surface and container beyond its ring.
    Charge eight vertex equivalents for that fixed cost. When above the
    high-water mark, give up the least area per unit of detail first. Only
    sub-block residuals of broad built-up cover can return to base terrain.
    """
    paint = [row for row in doc.get("surface_areas", [])
             if row["id"].startswith("regional-cover-") and row.get("style_id") == "ground/pavers"]
    units = sum(len(row["polygon"])+8 for row in paint)
    if units <= trigger:
        return doc
    options = []
    for row in paint:
        ring = row["polygon"]
        area = abs(sum(a[0]*b[1]-b[0]*a[1] for a,b in zip(ring, ring[1:]+ring[:1])))/2
        if area <= 120_000:
            options.append((area/(len(ring)+8), row["id"], area, row))
    omitted = set()
    for _, key, area, row in sorted(options):
        if units <= target:
            break
        units -= len(row["polygon"])+8
        counts["omitted_paving_fragments"] += 1
        counts["omitted_paving_cm2"] += area
        omitted.add(key)
        patches.append(dict(field="surface_areas", id=key, before=row, after=None))
    return dict(doc, surface_areas=[p for p in doc["surface_areas"] if p["id"] not in omitted])


def paint_pressure(roads):
    """Measure whole marked records and both joined neighbours after fitting."""
    nodes = defaultdict(list)
    for r in roads:
        nodes[r["from"]].append((r, 0))
        nodes[r["to"]].append((r, -1))
    cost, adjacent = {}, {}
    for r in roads:
        if not r.get("markings"):
            continue
        joins, peers = [], []
        for key, index in (("from", 0), ("to", -1)):
            group = nodes[r[key]]
            if len(group) != 2:
                joins.append(None)
                continue
            other, end = next((s, i) for s, i in group if s is not r or i != index)
            peers.append(other["id"])
            joins.append((xz(other["points"][1 if end == 0 else -2]), other["widths_cm"][end]))
        adjacent[r["id"]] = peers
        # The shared estimator accepts source metres at 1:D. D=100 makes
        # its unit conversion the identity for our adopted map centimetres.
        cost[r["id"]] = osm_paint.paint_segments([xz(p) for p in r["points"]], r["widths_cm"], 100, *joins)
    pressure = set()
    for key, peers in adjacent.items():
        if cost[key] + sum(cost.get(p,0) for p in peers) > osm_paint.PAINT_SEGMENTS:
            pressure.update([key, *peers])
    return pressure


def street_detail(document, source, pbf):
    from regional_composition import Frame, osm_notice
    notice = osm_notice(document)
    ids = {r["id"] for r in document["roads"] if not r.get("design") and main_streets.main_road(r, source)}
    groups = main_streets.road_sources(notice, ids)
    selected = {key for refs in groups.values() for key in refs}
    ways, nodes = main_streets.read_ways(pbf, notice["source"]["sha256"], selected)
    return main_streets.enrich(document, (groups, ways, nodes), Frame(notice), notice["source"]["license"],
                               obstacle_index(document)[0], paint_pressure)


def plan(document, street_source=None):
    source, trim = roles(document)
    roads = document["roads"]
    floors = {r["id"]: floor(r, source) for r in roads}
    patches = setbacks(document, roads, floors) if trim else []
    if patches:
        replacements = {p["id"]: p["after"] for p in patches}
        document = dict(document, buildings=[replacements.get(b["id"], b) for b in document["buildings"]])
    limits = obstacle_index(document)
    lines = STRtree([LineString(list(map(xz, r["points"]))) for r in roads])
    arms = defaultdict(list)
    for r in roads:
        arms[r["from"]].append((r, 0))
        arms[r["to"]].append((r, -1))
    goals = approach(arms, floors)
    locked = {node for node, group in arms.items() if fixed_mouth(group)}
    # Use fewer samples on long painted chains. Keep lane metadata and the
    # original stations if added curves would exceed the joined paint limit.
    detail = defaultdict(lambda: 2)
    for attempt in range(4):
        counts = Counter()
        candidates, result, fixed = [], [], []
        for i, r in enumerate(roads):
            w = floors[r["id"]]
            if not w or detail[r["id"]] < 0:
                counts["preserved_roads"] += 1
                fixed.append(r)
                result.append(r)
                continue
            ends = [goals.get((r["id"], end), w) for end in (0, -1)]
            new, targets, arcs = profile(r, w, ends, limits[int(r["kind"] != "ground")], lines, i, locked, detail[r["id"]])
            counts["rounded_bends"] += arcs
            candidates.append((new, targets))
            result.append(new)
        fit_widths(candidates, fixed, limits, arms, counts)
        result = [compact(r, old) if r is not old else old for r, old in zip(result, roads)]
        pressure = paint_pressure(result)
        if not pressure:
            break
        for key in pressure:
            detail[key] = 1-attempt
    else:
        raise ValueError("Fitted centre lines exceed the shared road paint limit")
    counts["paint_limited_roads"] = sum(v < 2 for v in detail.values())
    if patches:
        # Restore facades wherever an obstacle or a locked junction kept the
        # road narrow. Retain a conservative envelope for nearby junctions.
        paths = [LineString(list(map(xz, new["points"]))).buffer(
                     max(new["widths_cm"])*.8+30+(new.get("sidewalk_cm") or 0))
                 for new, old in zip(result, roads) if old != new]
        space = STRtree(paths)
        restored, kept = {}, []
        for patch in patches:
            old, new = patch["before"], patch["after"]
            if any(a != b and space.query(Polygon(a["footprint"]), predicate="intersects").size
                   for a, b in zip([old, *old.get("parts", [])], [new, *new.get("parts", [])])):
                kept.append(patch)
            else:
                restored[old["id"]] = old
        document = dict(document, buildings=[restored.get(b["id"], b) for b in document["buildings"]])
        patches = kept
    counts["setback_buildings"] = len(patches)
    document = limit_cover(document, patches, counts)
    if street_source:
        result, labels, details = street_detail(dict(document, roads=result), source, street_source)
        if labels:
            document = dict(document, pois=document.get("pois", []) + labels)
            patches.extend(dict(field="pois", id=p["id"], before=None, after=p) for p in labels)
        counts.update(details)
    costs = Counter()
    x0, z0 = document["bounds"]["min"]
    size = document["cell_size_cm"]
    max_x, max_z = document["bounds"]["max"]
    for r, new in zip(roads, result):
        if r == new:
            continue
        patches.append(dict(field="roads", id=r["id"], before=r, after=new))
        for x, y, z in new["points"]:
            costs[(int((min(x, max_x-1)-x0)//size), int((min(z, max_z-1)-z0)//size))] += 1
    cells = [dict(x=x, y=y) for (x,y), _ in sorted(costs.items(), key=lambda item: (-item[1],item[0]))[:16]]
    diagnostics = dict(errors=[], metrics=dict(cost_cells=cells), limit_warnings=[],
                       racing_roads=dict(counts=dict(counts), street_cm=STREET))
    return dict(document, roads=result), dict(patches=patches, payloads={}, diagnostics=diagnostics)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--kit", type=Path, required=True)
    args = parser.parse_args()
    parent = os.getppid()

    def watch():
        while os.getppid() == parent:
            time.sleep(.1)
        os._exit(3)

    threading.Thread(target=watch, daemon=True).start()
    request = json.loads(args.request.read_text())
    doc, report = plan(request["document"], request["generation"].get("street_source"))
    args.destination.mkdir(parents=True, exist_ok=False)
    (args.destination/"document.json").write_text(regional.canonical(doc))
    (args.destination/"generation.json").write_text(regional.canonical(report))
    print(regional.canonical(report["diagnostics"]["racing_roads"]))


if __name__ == "__main__":
    main()
