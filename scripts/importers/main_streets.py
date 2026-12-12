"""Street priority for city generalization and local source inspection."""
from collections import Counter
import hashlib
import math
from pathlib import Path
import unicodedata

from shapely import LineString, Point, STRtree

MAJOR = frozenset(("motorway", "trunk", "primary", "secondary", "tertiary"))
SOURCE_ERROR_M = .45


def main_class(highway, lanes=0):
    return ((highway or "").removesuffix("_link") in MAJOR or highway == "ramp"
            or (lanes or 0) >= 4)


def main_road(road, roles):
    parts = (road.get("style_id") or "").split("/")
    key = roles.get(road["id"], parts[1] if len(parts) > 1 else "")
    if key in ("preserve", "alley", "driveway", "parking_aisle", "unpaved", "shortcut"):
        return False
    return main_class(key, (road.get("markings") or {}).get("lanes", 0))


def road_sources(notice, ids):
    """OSM way IDs of the requested records, via the adopted source table."""
    try:
        from regional import receipt_rows
    except ModuleNotFoundError:
        from .regional import receipt_rows
    city = notice["coordinates"]["osm_city"]
    result = {}
    for i, group in enumerate(receipt_rows(city, "groups")):
        key = f"import-{notice['layer_id']}-{i}"
        for road in (key, key+"-loop"):
            if road not in ids:
                continue
            refs = (city["source_ids"][int(s)] for s in group["sources"])
            result[road] = [int(ref[4:]) for ref in refs if ref.startswith("way/")]
    return result


def read_ways(path, digest, selected):
    """Offline refresh of a previously adopted city. Materialize selected ways only."""
    import osmium
    path = Path(path)
    initial = path.stat()
    with path.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != digest:
            raise ValueError("OSM snapshot differs from the adopted city")
    tags = {"highway", "name", "ref", "lanes", "lanes:forward", "lanes:backward",
            "oneway"}
    ways, nodes = {}, {}
    if selected:
        for way in osmium.FileProcessor(path, osmium.osm.WAY).with_filter(osmium.filter.IdFilter(selected)):
            ways[way.id] = ([n.ref for n in way.nodes], {k:v for k,v in way.tags if k in tags})
        refs = {ref for ids, _ in ways.values() for ref in ids}
        if refs:
            for n in osmium.FileProcessor(path, osmium.osm.NODE).with_filter(osmium.filter.IdFilter(refs)):
                if n.location.valid():
                    nodes[n.id] = [n.location.lon, n.location.lat, n.tags.get("highway", ""),
                                   n.tags.get("crossing", ""), n.tags.get("crossing:markings", "")]
    final = path.stat()
    if (initial.st_ino, initial.st_size, initial.st_mtime_ns) != (final.st_ino, final.st_size, final.st_mtime_ns):
        raise ValueError("OSM snapshot changed during inspection")
    return ways, nodes


def endpoint(key):
    suffix = key.rpartition("-node-")
    if suffix[1] and suffix[2].isascii() and suffix[2].isdigit():
        return int(suffix[2])
    return None


def matched_refs(road, ids, ways):
    """Only a unique, open way with unambiguous endpoint order can move geometry."""
    a, b = endpoint(road["from"]), endpoint(road["to"])
    if not a or not b or a == b:
        return None
    found = None
    for key in sorted(set(ids)):
        refs, tags = ways.get(key, ([], {}))
        if refs.count(a) != 1 or refs.count(b) != 1:
            continue
        if found is not None:
            return None
        i, j = refs.index(a), refs.index(b)
        found = key, refs[i:j+1] if i < j else refs[j:i+1][::-1], tags, i < j
    return found


def refine_path(road, source, scale, obstacles, lines, owner):
    """Insert source bends into long straights without losing width stations."""
    if len(source.coords) < 3 or not source.is_simple or not source.length:
        return road
    old = lines.geometries[owner]
    deviation = old.hausdorff_distance(source)
    if not 9 <= deviation <= 450/scale:
        return road
    stations = []
    for point in list(source.simplify(SOURCE_ERROR_M*100/scale).coords)[1:-1]:
        stations.append((old.project(Point(point)), point))
    if stations != sorted(stations):
        return road
    points = [road["points"][0]]
    widths, surfaces = [], []
    distance = 0
    coords = list(old.coords)
    for i, (a, b) in enumerate(zip(coords, coords[1:])):
        width = road["widths_cm"][i]
        length = math.dist(a, b)
        start = distance
        distance += length
        lead = max(100, width*.65)
        candidates = [p for s, p in stations if start+lead < s < distance-lead]
        if candidates and deviation <= width*.45:
            # Keep straight leads at junctions and width changes. Only the
            # interior varies, so the existing arm order and mouths survive.
            t = lead*.70/length
            p = tuple(round(x+(y-x)*t) for x,y in zip(a,b))
            q = tuple(round(y+(x-y)*t) for x,y in zip(a,b))
            path = [a, p, *candidates, q, b]
            margin = width/2 + (road.get("sidewalk_cm") or 0) + 5
            interior = LineString(path[1:-1])
            gentle = all(math.dist(u, v) >= 50 and
                         math.dist(u, w) >= .98*(math.dist(u, v) + math.dist(v, w))
                         for u, v, w in zip(path, path[1:], path[2:]))
            if (gentle and not obstacles.query(interior, predicate="dwithin", distance=margin).size
                    and all(j == owner for j in lines.query(interior, predicate="dwithin",
                                                           distance=deviation+width*.28))):
                points.extend([round(x), 0, round(z)] for x,z in path[1:-1])
        points.append(road["points"][i+1])
        added = len(points)-len(widths)-1
        widths.extend([width]*added)
        surfaces.extend([road["surfaces"][i]]*added)
    if len(points) == len(road["points"]) or len(points) > 65536:
        return road
    curve = LineString([(x,z) for x,_,z in points])
    if (not curve.is_simple or curve.length > old.length*1.03
            or curve.hausdorff_distance(source) > deviation-6):
        return road
    return dict(road, points=points, widths_cm=widths, surfaces=surfaces)


def street_markings(road, tags, forward, ends, occupied):
    mark = road.get("markings")
    if not mark:
        return road
    revised = mark.copy()
    left, right = tags.get("lanes:forward", ""), tags.get("lanes:backward", "")
    if (not mark.get("one_way") and not mark.get("forward_lanes")
            and tags.get("oneway", "no") in ("no", "0", "false")
            and all(t.isascii() and t.isdigit() and 0 < len(t) <= 2 for t in (left, right))
            and int(left) > 0 and int(right) > 0 and int(left) != int(right)
            and int(left)+int(right) == mark["lanes"]):
        revised.update(forward_lanes=int(left if forward else right), center_line=True)
    for key, flag, node in zip(("from", "to"), ("crosswalk_start", "crosswalk_end"), ends):
        if (node[2] == "crossing" and node[3] not in ("no", "unmarked")
                and node[4] != "no" and road[key] not in occupied):
            revised[flag] = True
            occupied.add(road[key])
    return dict(road, markings=revised) if revised != mark else road


def label(ids, ways):
    """Do not guess a name for merged ways with conflicting evidence."""
    names = {}
    for key in sorted(set(ids)):
        tags = ways.get(key, ([], {}))[1]
        if tags.get("highway") in ("footway", "cycleway", "steps", "pedestrian", "path"):
            continue
        name = (tags.get("name") or tags.get("ref") or "").strip()
        if name and len(name) <= 64 and not any(unicodedata.category(c) in ("Cc", "Cf") for c in name):
            names.setdefault(name, key)
    return next(iter(names.items())) if len(names) == 1 else None


def enrich(doc, data, frame, license_text, obstacles, paint_pressure):
    """Return ordinary roads and named points without altering source records."""
    groups, ways, nodes = data
    roads = doc["roads"]
    lines = STRtree([LineString([(x, z) for x, _, z in r["points"]]) for r in roads])
    occupied = {r[end] for r in roads for end, flag in (("from","crosswalk_start"), ("to","crosswalk_end"))
                if (r.get("markings") or {}).get(flag)}
    result, names, counts = [], {}, Counter()
    for i, road in enumerate(roads):
        ids = groups.get(road["id"], [])
        match = matched_refs(road, ids, ways) if ids else None
        name = label([match[0]] if match else ids, ways)
        if name:
            text, key = name
            length = lines.geometries[i].length
            if text not in names or length > names[text][0]:
                names[text] = (length, i, key)
        new = road
        if (match and road["kind"] == "ground" and not road.get("design")
                and not (road.get("markings") or {}).get("median_width_cm")
                and all(p[1] == 0 for p in road["points"])):
            _, refs, tags, forward = match
            if all(k in nodes for k in refs):
                coords = [tuple(round(float(x)) for x in frame.to_map(*nodes[k][:2])) for k in refs]
                if all(math.dist(coords[j], lines.geometries[i].coords[j]) <= 2 for j in (0, -1)):
                    counts["matched_ground_segments"] += 1
                    new = refine_path(road, LineString(coords), frame.scale, obstacles, lines, i)
                    new = street_markings(new, tags, forward, (nodes[refs[0]], nodes[refs[-1]]), occupied)
        result.append(new)
    pressure = paint_pressure(result)
    if pressure:
        for i, road in enumerate(result):
            if road["id"] in pressure:
                result[i] = dict(roads[i], markings=road["markings"]) if road.get("markings") else roads[i]
        if paint_pressure(result):
            raise ValueError("street detail exceeds the joined paint budget")
    for r, old in zip(result, roads):
        if r["points"] != old["points"]:
            counts["restored_bends"] += 1
        if r.get("markings") != old.get("markings"):
            counts["updated_markings"] += 1
    labels = []
    used = {poi["id"] for poi in doc.get("pois", [])}
    budget = min(192, 20000-len(used))
    for text, (_, i, key) in sorted(names.items(), key=lambda row: (-row[1][0], row[0])):
        if len(labels) >= budget:
            break
        identity = "street-"+hashlib.sha256(text.encode()).hexdigest()[:20]
        if identity in used:
            continue
        path = LineString([(x, z) for x, _, z in result[i]["points"]])
        p = path.interpolate(.5, normalized=True)
        labels.append(dict(id=identity, category="street_name", name=text,
                           position=[round(p.x), round(p.y)],
                           source=dict(source=f"https://www.openstreetmap.org/way/{key}",
                                       license=license_text, notice="")))
    counts["street_names"] = len(labels)
    return result, labels, counts
