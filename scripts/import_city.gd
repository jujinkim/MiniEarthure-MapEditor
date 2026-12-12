extends RefCounted
const I18N := preload("./locale_text.gd")
const LIMITS := preload("./limit_warnings.gd")
const UNITS := preload("./import_units.gd")
const FURNITURE := ["builtin:signal_h", "builtin:signal_v", "builtin:bus_shelter", "builtin:subway_entrance", "builtin:station_sign", "builtin:bench", "builtin:shrub", "builtin:tree",
	"builtin:sign_speed_30", "builtin:sign_speed_40", "builtin:sign_speed_50", "builtin:sign_speed_60", "builtin:sign_speed_80", "builtin:sign_speed_100",
	"builtin:sign_crossing", "builtin:sign_stop", "builtin:sign_yield", "builtin:sign_children", "builtin:guide_sign",
	"builtin:street_tree_ginkgo", "builtin:street_tree_zelkova", "builtin:street_tree_plane", "builtin:street_tree_cherry", "builtin:street_tree_pine",
	"builtin:planter", "builtin:planter_square", "builtin:median_bed", "builtin:median_bed_pine",
	"builtin:city_streetlight_75", "builtin:city_streetlight_135", "builtin:city_streetlight_195", "builtin:city_streetlight_255",
	"builtin:city_streetlight_315", "builtin:city_streetlight_375",
	"builtin:city_streetlight_twin_75", "builtin:city_streetlight_twin_135"]
## Furniture count keys of street planting (osm_furniture street_trees, median_beds, planters).
const PLANTING_KEYS := ["street_trees", "median_beds", "planters"]
## Furniture count keys of city streetlights (osm_furniture streetlights).
const LAMP_KEY := "streetlights"
## Streetlight skips the summary reports apart from "no free spot".
const LAMP_UNPLACED := ["_covered", "_reach", "_median", "_spacing", "_limit"]

## Author corrections are tied to one immutable OSM snapshot, before optimization:
## width/lanes per way and/or segments re-routed between two adjacent source nodes.
static func road_override_error(value: Variant) -> String:
	if value is not Dictionary or value.size() != 2 or not value.has_all(["osm_sha256", "ways"]): return "road_overrides needs osm_sha256 and ways"
	if value.osm_sha256 is not String or RegEx.create_from_string("^[0-9a-f]{64}$").search(value.osm_sha256) == null: return "road_overrides requires the exact source SHA-256"
	if value.ways is not Array or value.ways.is_empty() or value.ways.size() > 10000: return "road_overrides ways must contain 1..10000 records"
	var seen := {}
	for row: Variant in value.ways:
		var shape := "road override needs source_id with width_m and lanes and/or segments"
		if row is not Dictionary or not row.has("source_id") or row.keys().any(func(k): return str(k) not in ["source_id", "width_m", "lanes", "segments"]): return shape
		var dimensions: bool = row.has("width_m") and row.has("lanes")
		if row.has("width_m") != row.has("lanes") or not (dimensions or row.has("segments")): return shape
		if row.source_id is not String or RegEx.create_from_string("^way/[1-9][0-9]*$").search(row.source_id) == null or seen.has(row.source_id): return "road override source IDs must be unique OSM ways"
		seen[row.source_id] = true
		if dimensions:
			if (row.lanes is not int and row.lanes is not float) or not is_finite(float(row.lanes)) or float(row.lanes) != floorf(float(row.lanes)) or row.lanes < 1 or row.lanes > 16: return "road override lanes must be an integer in 1..16"
			if (row.width_m is not int and row.width_m is not float) or not is_finite(float(row.width_m)) or row.width_m < 0.2 or row.width_m > 200: return "road override width_m must be finite and in .2..200"
		if row.has("segments"):
			var error := _segments_error(row.segments)
			if error != "": return error
	return ""

static func _node_id(value: Variant) -> bool:
	return (value is int or value is float) and is_finite(float(value)) and float(value) == floorf(float(value)) and float(value) >= 1 and float(value) < 1e15

const SEGMENTS_ERROR := "road override segments need 1..16 unique adjacent node pairs, max_displacement_m in (0, 5] and 1..256 [lon, lat] points"

static func _segments_error(segments: Variant) -> String:
	if segments is not Array or segments.is_empty() or segments.size() > 16: return SEGMENTS_ERROR
	var pairs := {}
	for segment: Variant in segments:
		if segment is not Dictionary or segment.size() != 4 or not segment.has_all(["from_node", "to_node", "max_displacement_m", "points"]): return SEGMENTS_ERROR
		if not _node_id(segment.from_node) or not _node_id(segment.to_node) or int(segment.from_node) == int(segment.to_node): return SEGMENTS_ERROR
		var pair := str([mini(int(segment.from_node), int(segment.to_node)), maxi(int(segment.from_node), int(segment.to_node))])
		if pairs.has(pair): return SEGMENTS_ERROR
		pairs[pair] = true
		var limit: Variant = segment.max_displacement_m
		if (limit is not int and limit is not float) or not is_finite(float(limit)) or float(limit) <= 0 or float(limit) > 5: return SEGMENTS_ERROR
		if segment.points is not Array or segment.points.is_empty() or segment.points.size() > 256: return SEGMENTS_ERROR
		for point: Variant in segment.points:
			if point is not Array or point.size() != 2 or point.any(func(v): return (v is not int and v is not float) or not is_finite(float(v))) or absf(float(point[0])) > 180 or absf(float(point[1])) > 90: return SEGMENTS_ERROR
	return ""

static func same_road_overrides(a: Variant, b: Variant) -> bool:
	if road_override_error(a) != "" or road_override_error(b) != "": return false
	if a.osm_sha256 != b.osm_sha256 or a.ways.size() != b.ways.size(): return false
	var rows := {}
	for row: Dictionary in a.ways: rows[row.source_id] = JSON.stringify(normalized(row), "", true, true)
	for row: Dictionary in b.ways:
		if rows.get(row.source_id) != JSON.stringify(normalized(row), "", true, true): return false
	return true

static func road_override_receipt(raw: Dictionary, requested: Dictionary) -> String:
	if not requested.has("road_overrides") and not raw.coordinates.has("road_overrides"): return ""
	var receipt: Variant = raw.coordinates.get("road_overrides")
	if receipt is not Dictionary or receipt.size() != 2 or not receipt.has_all(["request", "applied"]): return "Missing road override receipt."
	if raw.adapter != "osm-extract-v1" or not raw.coordinates.has("osm_city"): return "Road overrides require a city OSM import."
	var error := road_override_error(receipt.request)
	if error != "": return error
	if (not requested.is_empty() and not same_road_overrides(requested.get("road_overrides"), receipt.request)) or receipt.request.osm_sha256 != raw.source.sha256: return "Road overrides differ from the captured source/request."
	if receipt.applied is not Array or receipt.applied.size() < receipt.request.ways.size(): return "Incomplete road override receipt."
	var wanted := {}
	for row: Dictionary in receipt.request.ways: wanted[row.source_id] = row
	var found := {}
	for row: Variant in receipt.applied:
		if row is not Dictionary or not row.has_all(["source_id", "original_width_m", "original_lanes"]) or not wanted.has(row.source_id): return "Invalid applied road override."
		var asked: Dictionary = wanted[row.source_id]
		if asked.has("width_m") and (row.get("width_m") != asked.width_m or row.get("lanes") != asked.lanes): return "Applied road override differs from the request."
		if asked.has("segments") and (row.get("segments") is not Array or row.segments.size() != asked.segments.size()): return "Applied road override differs from the request."
		found[row.source_id] = true
	if found.size() != wanted.size(): return "Incomplete road override receipt."
	return ""

## Local paths are acquisition details; provenance/fingerprints use content hashes.
static func regional_input(value: Dictionary) -> Dictionary:
	var result := value.duplicate(true)
	for key: String in ["worldcover", "buildings", "landsat_ndvi"]:
		if result.get(key) is Dictionary: result[key].erase("path")
	return result

static func normalized(value: Variant) -> Variant:
	if value is float and is_finite(value) and value == floorf(value): return int(value)
	if value is Array: return value.map(normalized)
	if value is Dictionary:
		var result := {}
		for key: Variant in value: result[key] = normalized(value[key])
		return result
	return value

static func same_regional(a: Variant, b: Variant) -> bool:
	return normalized(a) == normalized(b)

static func regional_receipt(raw: Dictionary, requested: Dictionary) -> String:
	if not requested.has("regional") and not raw.coordinates.has("regional"): return ""
	var receipt: Variant = raw.coordinates.get("regional")
	if raw.adapter != "osm-extract-v1" or not raw.coordinates.has("osm_city") or receipt is not Dictionary or receipt.get("request") is not Dictionary or receipt.get("counts") is not Dictionary or receipt.get("objects") is not Array: return "Missing regional classification receipt."
	if not requested.is_empty() and (requested.get("regional") is not Dictionary or not same_regional(regional_input(requested.regional), receipt.request)): return "Regional inputs differ from the captured request."
	if receipt.request.get("version") != 1: return "Regional inputs must use v1."
	if receipt.request.has("overrides") and receipt.request.overrides.get("osm_sha256") != raw.source.sha256: return "Regional corrections differ from the captured OSM source."
	return ""

## A source-metre value of `cm` whole map centimetres at 1:denominator.
static func _map_cm(value: Variant, cm: int, denominator: int) -> bool:
	return (value is int or value is float) and absf(float(value) - cm * denominator / 100.0) < 1e-9

## Validate worker claims and complete source/record coverage before adoption.
static func validate(raw: Dictionary, requested: Dictionary, boundary: Script, notes: Array = []) -> String:
	var meta: Variant = raw.coordinates.get("osm_city")
	if meta == null: return "Missing requested city optimization." if requested.get("osm_city", false) else ""
	if raw.adapter != "osm-extract-v1" or not raw.coordinates.has("osm_stream") or meta is not Dictionary or meta.get("profile") != "scale-aware-city-v1" or not UNITS.valid_denominator(meta.get("scale_denominator")): return "Invalid city optimization profile."
	if not requested.is_empty() and requested.get("osm_city") != true: return "Unrequested city optimization."
	var denominator := int(meta.scale_denominator)
	if not requested.is_empty() and requested.get("osm_scale", UNITS.OSM_DENOMINATOR) != denominator: return "City map scale does not match the request."
	if not _map_cm(meta.get("grid_m"),1,denominator) or not boundary._count(meta.get("gap_m"),64) or int(meta.gap_m) not in [0,2,4,8,16,32,64]: return "Invalid city approximation settings."
	if not boundary._finite(meta.get("line_tolerance_m"),0,4) or not boundary._finite(meta.get("polygon_tolerance_m"),0,8) or not is_equal_approx(float(meta.line_tolerance_m),minf(4.0,float(meta.gap_m)/4.0)) or not is_equal_approx(float(meta.polygon_tolerance_m),minf(8.0,float(meta.gap_m)/4.0)): return "Invalid city approximation settings."
	var count_text := {"before":{"features":"City source features", "positions":"City source positions", "roads":"City source roads", "buildings":"City source buildings", "areas":"City source areas", "barriers":"City source barriers"},
		"after":{"features":"City output features", "positions":"City output positions", "roads":"City output roads", "buildings":"City output buildings", "areas":"City output areas", "barriers":"City output barriers"}}
	for key in ["before", "after"]:
		var counts: Variant = meta.get(key)
		if counts is not Dictionary: return "Missing city geometry counts."
		# Barriers are optional: layers without barriers keep their counts.
		if not counts.has("barriers"): counts = counts.merged({"barriers": 0})
		for field in ["features", "positions", "roads", "buildings", "areas", "barriers"]:
			if not boundary._soft(notes, "city_%s_%s" % [key, field], counts.get(field), (2000000 if field == "positions" else 250000) if key == "before" else (800000 if field == "positions" else 100000), count_text[key][field]): return "Invalid city geometry counts."
		if counts.features != counts.roads+counts.buildings+counts.areas+counts.barriers: return "City geometry category mismatch."
	if meta.after.features != raw.get("feature_count") or meta.after.positions < raw.get("point_count", 0) or not boundary._count(meta.get("protected_buildings"), meta.after.buildings): return "City output count mismatch."
	if not boundary._soft(notes, "city_unmerged_groups", meta.get("unmerged_numeric_groups"), 250000, "Unmerged city groups"): return "Invalid city retained group count."
	if not boundary._count(meta.get("painted_pedestrian_ways"),meta.before.roads): return "Invalid city ground paint count."
	if not boundary._count(meta.get("level_structures"),meta.before.roads): return "Invalid city ground-level structure count."
	if not boundary._count(meta.get("layered_buildings"),meta.before.buildings): return "Invalid city layered building count."
	if not boundary._count(meta.get("estimated_structure_roads"),meta.after.roads) or int(meta.estimated_structure_roads) != raw.coordinates.get("osm_estimated_structures",[]).size(): return "Invalid city estimated structure count."
	if not is_equal_approx(float(meta.get("vegetation_spacing_m", 0)), 5.0 * denominator) or meta.get("vegetation_density_per_mille") != 750: return "Invalid city vegetation estimates."
	if not boundary._count(meta.get("widened_roads"),meta.before.roads) or not _map_cm(meta.get("minimum_road_width_m"),20,denominator) or meta.get("surface_mappings") is not Array: return "Invalid city road approximations."
	LIMITS.over(notes, "city_surface_mappings", meta.surface_mappings.size(), 512, "City road surface mappings")
	var mapped := {}
	var mapped_count := 0
	for entry: Variant in meta.surface_mappings:
		if entry is not Dictionary or not boundary._text(entry.get("source")) or entry.get("target") not in ["asphalt","concrete","dirt","gravel","grass"] or not boundary._count(entry.get("features"),meta.before.roads) or mapped.has(entry.source): return "Invalid city surface mapping."
		mapped[entry.source] = true
		mapped_count += int(entry.features)
	if mapped_count > meta.before.roads: return "City surface mapping count exceeded."
	if meta.get("estimated_road_widths") is not Dictionary or not _map_cm(meta.get("road_clearance_m"),10,denominator) or not _map_cm(meta.get("building_clearance_m"),2,denominator) or not _map_cm(meta.get("polygon_partition_gap_m"),4,denominator) or meta.get("trimmed_building_sources") is not Array or meta.get("overlap_adjusted_sources") is not Array: return "Invalid city road approximations."
	var estimated_width_count := 0
	for kind: Variant in meta.estimated_road_widths:
		if not boundary._text(kind) or not boundary._count(meta.estimated_road_widths[kind],meta.before.roads): return "Invalid city road approximations."
		estimated_width_count += int(meta.estimated_road_widths[kind])
	if estimated_width_count > meta.before.roads: return "Invalid city road approximations."
	if meta.get("source_ids") is not Array or meta.source_ids.is_empty() or meta.source_ids.size() > meta.before.features or meta.get("groups") is not Array or meta.groups.size() != meta.after.features: return "Invalid city source mapping."
	var pattern := RegEx.new()
	pattern.compile("^(way|relation)/[1-9][0-9]{0,19}$")
	var sources := {}
	var excluded := {}
	for entry in raw.coordinates.get("osm_review", {}).get("excluded", []): excluded[entry.source_id] = true
	for source: Variant in meta.source_ids:
		if source is not String or pattern.search(source) == null or sources.has(source) or excluded.has(source): return "Invalid/duplicate/excluded city source."
		sources[source] = false
	for list: Array in [meta.trimmed_building_sources,meta.overlap_adjusted_sources]:
		var trimmed := {}
		for source: Variant in list:
			if source is not String or not sources.has(source) or trimmed.has(source): return "Invalid city road approximations."
			trimmed[source] = true
	if raw.get("patches") is not Array: return "Invalid city output records."
	var barrier_count := 0
	var water_count := 0
	var furniture_count := 0
	for patch: Variant in raw.patches:
		if patch is Dictionary and patch.get("field") == "zones":
			# City trees and scrub (map cm × D, per mille).
			var zone: Variant = patch.get("after")
			if zone is not Dictionary or zone.get("tree") is not Dictionary: return "Invalid city vegetation estimates."
			var planted := [int(zone.get("spacing_cm", -1)), int(zone.get("density_per_mille", -1))]
			var tree: Dictionary = zone.tree
			var scrub := str(tree.get("asset_id")) == "builtin:shrub"
			var allowed := [[400 * denominator, 500]] if scrub else [[500 * denominator, 750], [700 * denominator, 450], [900 * denominator, 300]]
			if planted not in allowed or tree.size() != 3 or str(tree.get("asset_id")) != ("builtin:shrub" if scrub else "builtin:city_tree") or int(tree.get("radius_cm", -1)) != (42 if scrub else 200) or int(tree.get("clearance_cm", -1)) != 30: return "Invalid city vegetation estimates."
		if patch is Dictionary and patch.get("field") == "barriers":
			var barrier: Variant = patch.get("after")
			if barrier is not Dictionary or barrier.get("kind") not in ["hedge", "fence", "wall"] or barrier.get("line") is not Array or barrier.line.size() < 2 or not boundary._count(barrier.get("height_cm"), 1000 * denominator) or not boundary._count(barrier.get("thickness_cm"), 100 * denominator): return "Invalid city barrier."
			barrier_count += 1
		if patch is Dictionary and patch.get("field") == "placements":
			var placed: Variant = patch.get("after")
			if placed is not Dictionary or placed.get("asset_id") not in FURNITURE or placed.get("position") is not Array or placed.position.size() != 3 or not boundary._count(placed.get("quarter_turns"), 3): return "Invalid city street furniture."
			furniture_count += 1
		if patch is Dictionary and patch.get("field") == "water_bodies":
			var body: Variant = patch.get("after")
			if body is not Dictionary or body.get("polygon") is not Array or body.polygon.size() < 3 or body.get("islands") is not Array or not body.islands.is_empty() or body.get("flow_cm_s") is not Array or body.flow_cm_s.size() != 2 or body.flow_cm_s.any(func(v: Variant) -> bool: return v != 0) or not (body.get("surface_cm") is int or body.get("surface_cm") is float) or not (body.get("bottom_cm") is int or body.get("bottom_cm") is float) or float(body.bottom_cm) >= float(body.surface_cm): return "Invalid city water."
			water_count += 1
		if patch is Dictionary and patch.get("field") == "buildings":
			var parts: Variant = patch.get("after", {}).get("parts", []) if patch.get("after") is Dictionary else null
			if parts is not Array or parts.size() > 255: return "Invalid city building parts."
			for part: Variant in parts:
				if part is not Dictionary or part.get("footprint") is not Array or part.footprint.size() < 3: return "Invalid city building parts."
	if barrier_count != int(meta.after.get("barriers", 0)): return "City barrier count mismatch."
	var street: Variant = raw.coordinates.get("osm_street_points", [])
	if street is not Array or street.size() > 100000: return "Invalid city street points."
	for item: Variant in street:
		if item is not Dictionary or item.get("kind") not in ["station", "subway_entrance", "bus_stop", "traffic_signals", "stop", "give_way", "tree"] or item.get("source_id") is not String or not str(item.source_id).begins_with("node/") or item.get("position") is not Array or item.position.size() != 2 or not boundary._finite(item.position[0], -100000000, 100000000) or not boundary._finite(item.position[1], -100000000, 100000000): return "Invalid city street points."
	var crop: Variant = raw.coordinates.get("osm_play_area", [])
	if crop is not Array or crop.size() > 16: return "Invalid city play area."
	for ring: Variant in crop:
		if ring is not Array or ring.size() < 3 or ring.size() > 512: return "Invalid city play area."
		for point: Variant in ring:
			if point is not Array or point.size() != 2 or not boundary._finite(point[0], -100000000, 100000000) or not boundary._finite(point[1], -100000000, 100000000) or point[0] != floor(point[0]) or point[1] != floor(point[1]): return "Invalid city play area."
	var furniture: Variant = meta.get("furniture", {})
	if furniture is not Dictionary: return "Invalid city street furniture."
	var expected_furniture := 0
	for key: String in furniture:
		if not key.begins_with("skipped_") and key != "over_limit": expected_furniture += int(furniture[key])
	if expected_furniture != furniture_count: return "City street furniture count mismatch."
	var water: Variant = meta.get("water", {})
	if water is not Dictionary or water_count != int(water.get("pieces", 0)) or water.get("dropped_sources", []) is not Array: return "City water count mismatch."
	for source: Variant in water.get("dropped_sources", []):
		if source is not String or pattern.search(source) == null or sources.has(source) or excluded.has(source): return "Invalid dropped city water sources."
	# Dropped barrier sources (bridge guard rails, below one map centimetre) are
	# disclosed, never also imported, and come from the cropped barrier sources.
	var dropped: Variant = meta.get("barriers", {}).get("dropped_sources", []) if meta.get("barriers", {}) is Dictionary else null
	if dropped is not Array or dropped.size() > int(meta.before.get("barriers", 0)): return "Invalid dropped city barrier sources."
	var dropped_ids := {}
	for source: Variant in dropped:
		if source is not String or pattern.search(source) == null or sources.has(source) or excluded.has(source) or dropped_ids.has(source): return "Invalid dropped city barrier sources."
		dropped_ids[source] = true
	var skipped: Variant = meta.get("skipped", {})
	if skipped is not Dictionary: return "Invalid skipped city inputs."
	for key: Variant in skipped:
		if key not in ["barrier_ways", "city_areas"] or not boundary._soft(notes, "city_skipped_" + key, skipped[key], 250000, "Skipped city inputs"): return "Invalid skipped city inputs."
	if int(skipped.get("barrier_ways", 0)) + int(skipped.get("city_areas", 0)) > int(raw.coordinates.osm_stream.selected.ways) + int(raw.coordinates.osm_stream.selected.relations): return "Invalid skipped city inputs."
	# Generated places and street furniture follow the mapped source records.
	var record_count: int = raw.patches.size()
	for index in range(raw.patches.size()):
		if raw.patches[index] is Dictionary and raw.patches[index].get("field") in ["pois", "placements"]:
			record_count = index
			break
	for index in range(record_count, raw.patches.size()):
		if raw.patches[index] is not Dictionary or raw.patches[index].get("field") not in ["pois", "placements"]: return "Noncontiguous city output mapping."
	var next_record := 0
	var references := 0
	for group: Variant in meta.groups:
		if group is not Dictionary or group.get("sources") is not Array or group.sources.is_empty() or group.get("records") is not Array or group.records.size() != 2 or group.get("name", "") is not String or str(group.get("name", "")).length() > 512 or group.get("estimated_height",false) is not bool: return "Invalid city aggregation mapping."
		if group.has("names"):
			if group.names is not Array or group.names.size() > group.sources.size(): return "Invalid city aggregation mapping."
			for name: Variant in group.names:
				if not boundary._text(name): return "Invalid city aggregation mapping."
		references += group.sources.size()
		var local_sources := {}
		for index: Variant in group.sources:
			if not boundary._count(index,meta.source_ids.size()-1) or local_sources.has(int(index)): return "Unknown/duplicate city aggregation source."
			local_sources[int(index)] = true
			sources[meta.source_ids[int(index)]] = true
		if not boundary._count(group.records[0],record_count) or not boundary._count(group.records[1],record_count) or group.records[0] != next_record: return "Noncontiguous city output mapping."
		next_record += int(group.records[1])
		if next_record > record_count: return "City output mapping exceeds records."
	if false in sources.values() or next_record != record_count: return "Incomplete city source/output coverage."
	LIMITS.over(notes, "city_mapping_references", references, 2000000, "City source mapping references")
	if paint_total(raw.patches, denominator) > PAINT_SEGMENTS: return "City road markings exceed the paint segment bound."
	return ""

## MapKit (road_paint.rs, road_style.rs) refuses more than 128 paint segments
## of a marked road plus its two-arm neighbours per cell, at display time.
## Checked for whole records (any cell size) on the adopted 1:D vertices.
const PAINT_SEGMENTS := 128
const PAINT_ROAD_FLOOR_CM := 1.0

static func _map_point(point: Array, denominator: int) -> Vector2:
	return Vector2(roundi(float(point[0]) / denominator), roundi(float(point[2]) / denominator))

static func _map_width(width: Variant, denominator: int) -> float:
	return maxf(roundi(float(width) / denominator), PAINT_ROAD_FLOOR_CM)

## Points of MapKit's fillet at p (road_plan.rs fillet), without rounding dedupe.
static func _arc(a: Vector2, p: Vector2, b: Vector2, width: float) -> int:
	var la := a.distance_to(p)
	var lb := p.distance_to(b)
	if la < 2.0 or lb < 2.0: return 1
	var u := (p - a) / la
	var v := (b - p) / lb
	var turn := absf(atan2(u.x * v.y - u.y * v.x, u.dot(v)))
	if turn < 0.001: return 1
	var radius := width / 2.0 + clampf(width * 0.15, 20.0, 100.0)
	var tangent := tan(turn / 2.0)
	var r := minf(minf(radius * tangent, 0.45 * la), 0.45 * lb) / tangent
	var step := minf(PI / 18.0, 2.0 * acos(clampf(1.0 - 1.0 / maxf(r, 1.0), -1.0, 1.0)))
	return int(ceil(ceil(turn / step) / 2.0)) * 2 + 1

## Paint path segments of one marked road: a point per free end, a fillet arc
## per interior vertex and half of the join arc at each two-arm end, whose
## neighbour vertex and width are `joins[end]` ([] when the end is free).
static func paint_segments(road: Dictionary, denominator: int, joins: Array) -> int:
	var points: Array = road.points
	var xy: Array = points.map(func(point: Array) -> Vector2: return _map_point(point, denominator))
	var w: Array = road.widths_cm.map(func(width: Variant) -> float: return _map_width(width, denominator))
	var total := 0
	for n in range(1, xy.size() - 1): total += _arc(xy[n - 1], xy[n], xy[n + 1], maxf(w[n - 1], w[n]))
	for end in 2:
		var join: Array = joins[end]
		if join.is_empty():
			total += 1
			continue
		var arc := _arc(join[0], xy[0], xy[1], maxf(join[1], w[0])) if end == 0 else _arc(xy[-2], xy[-1], join[0], maxf(w[-1], join[1]))
		var half := int((arc - 1) / 2.0)
		total += arc - half if end == 0 else half + 1
	return total - 1

## The largest paint total of a marked road plus its marked two-arm neighbours.
static func paint_total(patches: Array, denominator: int) -> int:
	var ends := {}
	var marked: Array = []
	for patch: Variant in patches:
		if patch is not Dictionary or patch.get("field") != "roads" or patch.get("after") is not Dictionary: continue
		var road: Dictionary = patch.after
		if road.get("points") is not Array or road.get("widths_cm") is not Array or road.points.size() < 2 or road.widths_cm.size() != road.points.size() - 1:
			if road.get("markings") != null: return PAINT_SEGMENTS + 1
			continue
		ends.get_or_add(str(road.get("from")), []).append([road, 0])
		ends.get_or_add(str(road.get("to")), []).append([road, 1])
		if road.get("markings") != null: marked.append(road)
	var neighbours := {}
	var estimates := {}
	for road: Dictionary in marked:
		var joins: Array = []
		var others: Array = []
		for end in 2:
			var list: Array = ends[str(road["from" if end == 0 else "to"])]
			var join: Array = []
			if list.size() == 2:
				for arm: Array in list:
					if is_same(arm[0], road) and arm[1] == end: continue
					var other: Dictionary = arm[0]
					var at: int = 1 if arm[1] == 0 else other.points.size() - 2
					join = [_map_point(other.points[at], denominator), _map_width(other.widths_cm[0 if arm[1] == 0 else -1], denominator)]
					others.append(other.id)
			joins.append(join)
		estimates[road.id] = paint_segments(road, denominator, joins)
		neighbours[road.id] = others
	var worst := 0
	for road: Dictionary in marked:
		var total: int = estimates[road.id]
		for id: Variant in neighbours[road.id]: total += int(estimates.get(id, 0))
		worst = maxi(worst, total)
	return worst

## Sum of the `skipped_*` furniture counts whose key passes `keep` (road-sign
## keys all contain "_signs"; street planting keys one of PLANTING_KEYS).
static func _skipped(furniture: Dictionary, keep: Callable) -> int:
	return furniture.keys().filter(func(k: String) -> bool: return k.begins_with("skipped_") and keep.call(k)).reduce(func(sum: int, k: String) -> int: return sum + int(furniture[k]), 0)

static func _planting(key: String) -> bool:
	return PLANTING_KEYS.any(func(kind: String) -> bool: return key.contains(kind))

static func summary(meta: Dictionary) -> String:
	var denominator := float(meta.scale_denominator)
	var result := I18N.t("Automatic city optimization · 1:%d\nFeatures: %d → %d · positions: %d → %d\nRoads: %d → %d · buildings: %d → %d · areas: %d → %d\nSimplification level: %.2f source m (%.2f map m). Every building keeps its own footprint; landmark/tall buildings, road corridors and courtyards remain protected.\nBuilding heights without source tags are estimates; exact source mappings are retained.\nRoad surfaces are game-material approximations: %s. Roads widened to the 20 cm map minimum: %d.\n") % [int(denominator),meta.before.features,meta.after.features,meta.before.positions,meta.after.positions,meta.before.roads,meta.after.roads,meta.before.buildings,meta.after.buildings,meta.before.areas,meta.after.areas,float(meta.gap_m),float(meta.gap_m)/denominator,JSON.stringify(meta.surface_mappings),meta.widened_roads]
	result += I18N.t("Paths, footways, cycleways and steps painted as drivable ground, not roads: %d ways.\n") % meta.painted_pedestrian_ways
	result += I18N.t("Bridges, tunnels and layered ways without source heights that cross no other road, or only painted paths when no height can be estimated, are drawn at ground level: %d ways (estimate).\n") % meta.level_structures
	result += I18N.t("Buildings above other features (positive layer, not roof canopies) stand on the ground: %d sources (estimate).\n") % meta.layered_buildings
	result += I18N.t("Overpasses and underpasses without source heights use estimated 6 m levels and ramps up to 8%%: %d structure roads (not surveyed).\n") % meta.estimated_structure_roads
	var rules: Dictionary = meta.get("road_rules", {})
	if not rules.is_empty():
		var sidewalks := 0
		for key: String in rules:
			if key.begins_with("sidewalk_cm_") and key != "sidewalk_cm_0": sidewalks += int(rules[key])
		result += I18N.t("City road rules: %d dual carriageways merged into two-way roads (%d one-way ways, %d median links); %d widths from lane counts; %d service ways and %d tracks painted as drivable ground; %d roads with sidewalks; %d roads with lane markings and %d junction crosswalks (estimates).\n") % [int(rules.get("dual_merged_pairs", 0)), int(rules.get("dual_merged_ways", 0)), int(rules.get("dual_absorbed_links", 0)), int(rules.get("lane_widths", 0)), int(rules.get("painted_service", 0)), int(rules.get("painted_track", 0)), sidewalks, int(rules.get("marked", 0)), int(rules.get("crosswalks", 0))]
	var records: Dictionary = meta.get("building_records", {})
	var barriers: Dictionary = meta.get("barriers", {})
	var paint: Dictionary = meta.get("ground_paint", {})
	if not records.is_empty() or not barriers.is_empty():
		result += I18N.t("City sites: %d building records with %d solids (nearby buildings of one site and category share a record as separate parts).\n") % [int(records.get("records", 0)), int(records.get("solids", 0))]
		var estimates: Dictionary = meta.get("building_heights", {})
		result += I18N.t("Building heights: %d tagged heights below 2.6 m per tagged level use 3 m per level; %d untagged buildings take the median height of at least 3 tagged neighbours of their use within 60 m (whole storeys ± one seeded storey); %d apartment-complex blocks whose tagged neighbours are all below 12 m skip the tower rule (estimates).\n") % [int(estimates.get("levels_over_low_height", 0)), int(estimates.get("neighbour_median", 0)), int(estimates.get("complex_skipped", 0))]
		result += I18N.t("Barriers: %d pieces from %d explicit OSM barrier ways and %d pieces of %d inferred site perimeters, opened at paths, painted driveways and gates; heights are estimates.\n") % [int(barriers.get("explicit_records", 0)), int(barriers.get("explicit_ways", 0)), int(barriers.get("inferred_records", 0)), int(barriers.get("inferred_sites", 0))]
		result += I18N.t("Ground paint: %d pieces (pedestrian %d, grass %d, asphalt %d, concrete %d, dirt %d, gravel %d) over natural grass ground unless the map has a user surface. Rock, gravel and earth materials are estimates.\n") % [int(paint.get("pieces", 0)), int(paint.get("pedestrian", 0)), int(paint.get("grass", 0)), int(paint.get("asphalt", 0)), int(paint.get("concrete", 0)), int(paint.get("dirt", 0)), int(paint.get("gravel", 0))]
		var places: Dictionary = meta.get("places", {})
		result += I18N.t("Places: %d named OSM places become map points (stations, landmarks, schools, hospitals, shops; highest ranked first); %d bus stops, stations, subway entrances, traffic signals, stop/give-way nodes and trees place generated street furniture, road signs and street trees.\n") % [int(places.get("points", 0)), int(places.get("street", 0))]
		var furniture: Dictionary = meta.get("furniture", {})
		result += I18N.t("Street furniture: %d signal poles at marked junctions, %d bus shelters, %d subway entrances and %d station signs beside the road; parks get %d trees, %d benches and %d shrubs from fixed seeds. Shapes and spots are generated, not surveyed; %d candidates without a free spot are skipped.\n") % [int(furniture.get("signals", 0)), int(furniture.get("bus_stop", 0)), int(furniture.get("subway_entrance", 0)), int(furniture.get("station", 0)), int(furniture.get("park_tree", 0)), int(furniture.get("park_bench", 0)), int(furniture.get("park_shrub", 0)), _skipped(furniture, func(k: String) -> bool: return not k.contains("_signs") and not _planting(k) and not k.contains(LAMP_KEY))]
		result += I18N.t("Road signs: %d speed limits, %d stop and %d yield signs, %d crossing and %d children-protection signs beside the road and %d overhead guide signs on signalled arterial approaches, derived from the road graph, markings, OSM stop/give-way nodes, road classes, posted speeds and school sites; not surveyed. Skipped: %d candidates without a free spot, %d over a per-kind or layer limit, %d stop/give-way nodes without a junction road in reach.\n") % [int(furniture.get("speed_signs", 0)), int(furniture.get("stop_signs", 0)), int(furniture.get("yield_signs", 0)), int(furniture.get("crossing_signs", 0)), int(furniture.get("children_signs", 0)), int(furniture.get("guide_signs", 0)),
			_skipped(furniture, func(k: String) -> bool: return k.contains("_signs") and not k.ends_with("_limit") and k != "skipped_tagged_signs"),
			_skipped(furniture, func(k: String) -> bool: return k.contains("_signs") and k.ends_with("_limit")), int(furniture.get("skipped_tagged_signs", 0))]
		result += I18N.t("Street trees and flower beds: %d street trees (%d at OSM trees) in tree pits beside the curb of sidewalk roads, one species per street; %d median beds (%d with pines) between one-way pairs and %d planters along building fronts. Generated, not surveyed. Skipped: %d candidates without a free spot, %d over a per-kind or layer limit.\n") % [
			int(furniture.get("street_trees", 0)) + int(furniture.get("street_trees_osm", 0)), int(furniture.get("street_trees_osm", 0)),
			int(furniture.get("median_beds", 0)) + int(furniture.get("median_beds_pine", 0)), int(furniture.get("median_beds_pine", 0)), int(furniture.get("planters", 0)),
			_skipped(furniture, func(k: String) -> bool: return _planting(k) and not k.ends_with("_limit")), _skipped(furniture, func(k: String) -> bool: return _planting(k) and k.ends_with("_limit"))]
		result += I18N.t("Streetlights: %d along arterials and collectors (%d in opposite pairs, %d staggered, %d on one side, %d twin lamps in narrow medians), poles behind the sidewalk with the head over the lanes, in the gaps between street trees. Generated, not surveyed. Skipped: %d stations without a free spot, %d covered by another lamp, %d sidewalks too wide or medians too narrow for an arm, %d over the layer budget.\n") % [
			int(furniture.get("streetlights_opposite", 0)) + int(furniture.get("streetlights_staggered", 0)) + int(furniture.get("streetlights_one_side", 0)) + int(furniture.get("streetlights_twin", 0)),
			int(furniture.get("streetlights_opposite", 0)), int(furniture.get("streetlights_staggered", 0)), int(furniture.get("streetlights_one_side", 0)), int(furniture.get("streetlights_twin", 0)),
			_skipped(furniture, func(k: String) -> bool: return k.contains(LAMP_KEY) and not LAMP_UNPLACED.any(func(e: String) -> bool: return k.ends_with(e))),
			int(furniture.get("skipped_streetlights_covered", 0)), int(furniture.get("skipped_streetlights_reach", 0)) + int(furniture.get("skipped_streetlights_median", 0)),
			int(furniture.get("skipped_streetlights_spacing", 0)) + int(furniture.get("skipped_streetlights_limit", 0))]
		for evidence: Dictionary in meta.get("water_crossing_evidence", []).slice(0, 40):
			result += "%s: %s (%.1f source m)\n" % [evidence.source_id, evidence.reason, evidence.water_length_m]
		var water: Dictionary = meta.get("water", {})
		result += I18N.t("Water: %d pieces from %d water areas and %d waterways (ribbons at their width), cut by roads and walking ways; surface level and depth are estimates; %d waterways wholly under roads are not imported.\n") % [int(water.get("pieces", 0)), int(water.get("areas", 0)), int(water.get("waterways", 0)), water.get("dropped_sources", []).size()]
		var skipped: Dictionary = meta.get("skipped", {})
		result += I18N.t("Not imported: %d barrier sources dropped (guard rails on bridges, wholly within gates or crossings, shorter than one map centimetre), %d barrier ways off the ground or with unsupported tags, %d city-only areas that cannot be imported.\n") % [barriers.get("dropped_sources", []).size(), int(skipped.get("barrier_ways", 0)), int(skipped.get("city_areas", 0))]
	result += I18N.t("Complex polygons are partitioned with a %.2f source m separation (%.2f map m); source IDs and courtyards remain recorded.\n") % [meta.polygon_partition_gap_m,meta.polygon_partition_gap_m/denominator]
	result += I18N.t("Forest/orchard trees are illustrative estimates: %.0f source m spacing (%.0f map m), %d%% density. All source area boundaries remain represented; individual tree locations are not surveyed.\n") % [meta.vegetation_spacing_m,meta.vegetation_spacing_m/denominator,meta.vegetation_density_per_mille/10]
	return result + I18N.t("Estimated road widths by class: %s. Building sources cut for road clearance: %d; adjusted for overlapping buildings: %d.\nNames and source IDs of enclosed buildings are retained in their containing volume. Geometry changes are approximations; originals stay unchanged.\n") % [JSON.stringify(meta.estimated_road_widths),meta.trimmed_building_sources.size(),meta.overlap_adjusted_sources.size()]
