extends RefCounted
## One owned child generates, validates and prepares a reviewable result.
const FILES := preload("./authoring_files.gd")
const SNAPSHOT := preload("./project_snapshot.gd")
const COMMAND := preload("./import_command.gd")
const LIMITS := preload("./limit_warnings.gd")
const HISTORY := preload("./history_codec.gd")

static func validate(request: Dictionary, directory: String, identity: String, progress: Callable) -> Dictionary:
	var output := {"ok":false,"request":identity}
	var failure := ""
	if request.get("request") != identity or request.get("generation") is not Dictionary or request.get("document") is not Dictionary or request.get("python") is not String or request.python.is_empty():
		failure = "Invalid environment generation request."
	progress.call("source",0,0)
	var regional_job: bool = request.get("generation") is Dictionary and request.generation.has("regional")
	var racing_job: bool = request.get("generation") is Dictionary and request.generation.get("racing_roads") == true
	var modules := ["environment_generation.py","environment_profiles.py","environment_assets.py","environment_layout.py","environment_composition.py","environment_metrics.py","asset_derivatives.py","reference_maps.py","driving_features.py","city_assets.py","driving_school_map.py"]
	if regional_job: modules = ["regional_composition.py"]
	if racing_job: modules = ["city_racing.py", "regional_composition.py"]
	if regional_job or racing_job:
		for module: String in ["regional.py","regional_road_conflicts.py","osm_furniture.py","osm_paint.py","main_streets.py"]:
			if failure != "": break
			failure = FILES.write_new(directory.path_join(module),FileAccess.get_file_as_string("res://scripts/importers/"+module).to_utf8_buffer())
	if regional_job and failure == "": failure = FILES.write_new(directory.path_join("kit/godot/regional_catalog.json"),FileAccess.get_file_as_bytes("res://addons/mapkit/godot/regional_catalog.json"))
	for module: String in modules:
		if failure != "": break
		failure = FILES.write_new(directory.path_join(module),FileAccess.get_file_as_string("res://scripts/"+module).to_utf8_buffer())
	if not regional_job and not racing_job and failure == "": failure = FILES.write_new(directory.path_join("kit/godot/driving_templates.json"),FileAccess.get_file_as_bytes("res://addons/mapkit/godot/driving_templates.json"))
	# Only public library sources are staged. They remain unchanged.
	for library: String in ([] if regional_job or racing_job else ["richer-library","arcade-library"]):
		if failure != "": break
		var base := "res://addons/mapkit/assets/"+library
		var library_text := FileAccess.get_file_as_string(base.path_join("library.json"))
		var inventory: Variant = JSON.parse_string(library_text)
		if inventory is not Dictionary:
			failure = "Missing environment asset library."
			break
		failure = FILES.write_new(directory.path_join("kit/assets/"+library+"/library.json"),library_text.to_utf8_buffer())
		for record: Dictionary in inventory.assets:
			if failure != "": break
			if not SNAPSHOT.safe_relative(record.path): failure = "Unsafe environment library asset."; break
			var read := FILES.read(base.path_join(record.path))
			failure = str(read.error) if read.has("error") else FILES.write_new(directory.path_join("kit/assets/"+library).path_join(record.path),read.bytes)
	var generated := directory.path_join("generated")
	if failure == "":
		var messages: Array = []
		var status := OS.execute(request.python,PackedStringArray(["-B",directory.path_join(modules[0]),directory.path_join("request.json"),generated,"--kit",directory.path_join("kit")]),messages,true)
		if status != 0: failure = "Environment generation failed: "+str(messages).right(1800)
	var report := {}
	var candidate := {}
	var blobs := {}
	var snapshot := {}
	var prepared := {}
	var hashes := {}
	var cells: Array = []
	var notes: Array = []
	if failure == "":
		var raw := preload("./document_files.gd").new().read_json(generated.path_join("generation.json"))
		var source := preload("./document_files.gd").new().read_json(generated.path_join("document.json"))
		if raw.has("error") or source.has("error"): failure = "Missing generation result."
		else:
			report = raw.value
			candidate = source.value
			# Inspect bounded representative dense cells, not a whole-world bake.
			for cost: Dictionary in report.diagnostics.metrics.cost_cells:
				cells.append(Vector2i(int(cost.x),int(cost.y)))
			if cells.is_empty(): cells.append(Vector2i.ZERO)
	if failure == "":
		for path: String in report.payloads:
			if not SNAPSHOT.safe_relative(path): failure = "Unsafe generation payload."; break
			var read := FILES.read(generated.path_join(path))
			if read.has("error") or FILES.digest(read.bytes) != report.payloads[path]: failure = "Generation payload changed."; break
			blobs[path] = read.bytes
	if failure == "":
		progress.call("validate",0,1)
		var store := preload("./document_store.gd").new()
		store.document = request.document
		store.project_path = request.project
		var context := {"scratch":directory.path_join("candidate"),"progress":progress,"hashes":hashes,"limit_warnings":notes}
		if request.generation.mode == "new":
			store.document = candidate
			store.project_path = generated
			failure = FILES.validate(store,candidate,blobs,cells,context)
			if failure == "":
				var captured := SNAPSHOT.capture(candidate,generated)
				failure = str(captured.error) if not captured.ok else ""
				if failure == "": snapshot = captured.data
		else:
			# Composite keys use Godot's canonical representation, exactly as the
			# store's normal history/recovery path does.
			for patch: Dictionary in report.patches:
				if patch.field in ["attributions","heightmaps"]:
					patch.id = store.record_id(patch.field,patch.after if patch.after != null else patch.before)
			if report.patches.is_empty():
				failure = FILES.validate(store,candidate,blobs,cells,context)
				progress.call("prepare",1,1)
				report.noop = true
			else:
				failure = FILES.apply(store,"Fit city roads" if racing_job else "Complete selected environment",report.patches,blobs,cells,true,context.merged({"prepared":prepared}))
		if failure == "" and request.generation.mode == "new":
			progress.call("prepare",0,1)
			progress.call("prepare",1,1)
	if failure == "":
		progress.call("recheck",0,0)
		for path: String in hashes:
			var source_root: String = generated if request.generation.mode == "new" else request.project
			if FileAccess.get_sha256(source_root.path_join(path)) != hashes[path]: failure = "Project changed during generation."
	if failure == "":
		# The prepared command, not the helper's size estimate, decides whether
		# applying releases Undo; Godot-side authoring warnings join the report.
		var diagnostics: Dictionary = report.diagnostics
		var reported: Variant = diagnostics.get("limit_warnings")
		var limits: Array = reported.filter(func(entry): return entry is not Dictionary or entry.get("code") != "undo_history") if reported is Array else []
		if not prepared.is_empty() and prepared.command.get("history_released", false):
			LIMITS.note(limits, "undo_history", int(prepared.command.bytes), HISTORY.RETAINED_LIMIT, "Applying this change releases earlier Undo history")
		LIMITS.merge(limits, notes)
		diagnostics.limit_warnings = limits
	if failure == "":
		# The prepared command/snapshot already carries ownership and patches.
		# Keep one copy in the bounded transfer instead of repeating authoring JSON.
		for redundant: String in ["patches","owned","metadata"]: report.erase(redundant)
		var bundle := {"request":identity,"report":report,"payloads":blobs,"snapshot":snapshot,"source_hashes":hashes}
		if not prepared.is_empty(): bundle.prepared = COMMAND.encode(prepared)
		failure = COMMAND.write_bundle(directory,bundle,output)
		output.payloads = JSON.stringify(hashes).sha256_text()
	output.ok = failure == ""
	if failure != "": output.error = {"code":"E_IMPORT_NATIVE","message":failure.left(2000)}
	return output
