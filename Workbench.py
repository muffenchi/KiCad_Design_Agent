"""Routes for project inspection and supplier-backed part decisions."""
import csv, json, re, subprocess, tempfile
from pathlib import Path
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
import ai, core, suppliers

KINDS = {"R": "Resistors", "C": "Capacitors", "L": "Inductors", "D": "Diodes and LEDs", "Q": "Transistors",
         "U": "ICs", "J": "Connectors", "P": "Connectors", "Y": "Crystals", "SW": "Switches", "F": "Fuses"}
PROMPT = """Suggest up to 3 equivalents for the part in the task, preferably sold by the named supplier.
Answer from your own knowledge; do not use tools or read files.
Return YAML only: alternatives: a list of mappings with mpn, pros, cons (one short quoted line each)."""
EVALUATE_PROMPT = """Evaluate this supplier candidate for the specified existing KiCad component references.
Use Copper MCP read-only inspection when useful. Do not modify files or assume unseen electrical ratings.
Return YAML only with: fit (yes/no/uncertain), recommendation (one concise line),
risks (short list), checks (short list of datasheet or project facts to verify).
Use only supplied catalog facts and project facts; mark unknown facts as unknown."""

REPORT_PROMPT = """Review the selected KiCad project for the topic in the task. Inspect it read-only with
the Copper MCP tools and do not modify files. Return YAML only: summary (one quoted line); findings: list of
mappings with severity (high, medium or low), refs (list of reference designators), issue, action
(one short quoted line each); unknowns (list of what could not be checked)."""

class ReportRequest(BaseModel):
    topic: str = Field(min_length=1, max_length=200)

class PartRequest(BaseModel):
    supplier: str
    mpn: str = ""
    lcsc: str = ""
    sku: str = ""
    maker: str = ""
    description: str = ""
    value: str = ""
    footprint: str = ""
    kind: str = ""
    note: str = ""
    references: str = ""
    current_mpn: str = ""
    current_lcsc: str = ""
    price: str | int | float | None = None
    stock: str | int | None = None
    url: str = ""
    datasheet: str = ""
    params: dict = Field(default_factory=dict)

def extract_project_spec(project):
    """Read board outline dimensions, copper stack, and route-rule facts from KiCad."""
    project = Path(project).resolve()
    result = {
        "project_name": project.name,
        "project_file": None,
        "schematic_file": None,
        "board_file": None,
        "board": {},
        "copper_layers": [],
        "errors": [],
    }
    project_files = sorted(project.glob("*.kicad_pro"))
    if project_files:
        result["project_file"] = project_files[0].name
        result["project_name"] = project_files[0].stem
        schematic = project_files[0].with_suffix(".kicad_sch")
        result["schematic_file"] = schematic.name if schematic.is_file() else None
        board_file = project_files[0].with_suffix(".kicad_pcb")
        result["board_file"] = board_file.name if board_file.is_file() else None
    else:
        result["errors"].append(f"No .kicad_pro file found in {project}.")
        return result

    if not result["board_file"]:
        result["errors"].append("No PCB board file exists yet; board dimensions and layer stack are not detected.")
        return result

    board_path = project / result["board_file"]
    try:
        board_text = board_path.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        result["errors"].append(f"Could not read PCB layer definitions: {error}")
        ai.LOGGER.exception("PCB layer definitions could not be read: board=%s", board_path)
        return result
    layer_section = re.search(r"(?m)^[ \t]*\(layers[ \t]*\r?\n(.*?)(?:\r?\n)[ \t]*\)", board_text, re.S)
    if layer_section:
        result["copper_layers"] = re.findall(
            r'(?m)^[ \t]*\(\d+[ \t]+"([^"]+)"[ \t]+(?:signal|power)\b',
            layer_section.group(1),
        )

    try:
        cli = core.find_kicad_cli()
    except FileNotFoundError as error:
        cli = None
        result["errors"].append(str(error))
    if not cli:
        result["errors"].append("kicad-cli is unavailable; board outline and design-rule statistics were not read.")
        return result

    with tempfile.TemporaryDirectory(prefix="kicad-design-agent-") as temp_dir:
        output = Path(temp_dir) / "board-stats.json"
        command = [cli, "pcb", "export", "stats", "--format", "json", "--output", str(output), str(board_path)]
        ai.LOGGER.info("KiCad board specification extraction started: executable=%s board=%s", cli, board_path)
        try:
            completed = subprocess.run(command, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as error:
            ai.LOGGER.exception("KiCad board statistics process failed: board=%s", board_path)
            result["errors"].append(f"Could not run KiCad board statistics: {type(error).__name__}: {error}")
            return result
        if completed.returncode or not output.is_file():
            detail = completed.stderr[-1000:].strip() or completed.stdout[-1000:].strip()
            ai.LOGGER.error("KiCad board statistics failed: return_code=%s stderr=%s",
                            completed.returncode, detail)
            result["errors"].append(f"KiCad board statistics failed (exit {completed.returncode}): {detail}")
            return result
        try:
            report = json.loads(output.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            result["errors"].append(f"Could not read KiCad board statistics: {error}")
            return result

    board = report.get("board", {})
    def numeric(value):
        match = re.search(r"-?\d+(?:\.\d+)?", str(value or ""))
        return float(match.group()) if match else None

    result["board"] = {
        "has_outline": board.get("has_outline"),
        "width_mm": numeric(board.get("width")),
        "height_mm": numeric(board.get("height")),
        "area_mm2": numeric(board.get("area")),
        "thickness_mm": numeric(board.get("board_thickness")),
        "min_track_clearance_mm": numeric(board.get("min_track_clearance")),
        "min_track_width_mm": numeric(board.get("min_track_width")),
        "min_drill_diameter_mm": numeric(board.get("min_drill_diameter")),
    }
    ai.LOGGER.info("KiCad board specification extracted: board=%s dimensions=%sx%s layers=%s",
                   board_path, result["board"].get("width_mm"), result["board"].get("height_mm"),
                   result["copper_layers"])
    return result

def project_parts(project):
    project = project.resolve()
    pros = sorted(project.glob("*.kicad_pro"))
    ai.LOGGER.info("Project parts loading started: project=%s", project)
    if not pros:
        raise ValueError(f"No .kicad_pro file was found directly in the selected project folder: {project}")
    try:
        cli = core.find_kicad_cli()
    except FileNotFoundError as error:
        ai.LOGGER.error("KiCad CLI configuration is invalid: %s", error)
        raise ValueError(str(error)) from error
    if not cli:
        raise ValueError("kicad-cli was not found. Install KiCad or set KICAD_CLI to its full executable path.")
    schematic = pros[0].with_suffix(".kicad_sch")
    if not schematic.is_file():
        raise ValueError(f"The project has no schematic file beside {pros[0].name}: {schematic}")

    out = core.state(project) / "project_bom.csv"
    out.unlink(missing_ok=True)
    names = "Reference,Value,Footprint,LCSC,LCSC Part,MPN,Manufacturer Part Number"
    command = [cli, "sch", "export", "bom", "-o", str(out), "--fields", names + ",${QUANTITY}",
               "--labels", names + ",Qty", "--group-by", "Value,Footprint,LCSC,LCSC Part,MPN",
               str(schematic)]
    ai.LOGGER.info("KiCad BOM export started: executable=%s schematic=%s", cli, schematic)
    r = subprocess.run(command, capture_output=True, text=True)
    if r.returncode or not out.exists():
        ai.LOGGER.error("KiCad BOM export failed: return_code=%s stderr=%s",
                        r.returncode, r.stderr[-1000:])
        raise RuntimeError(f"KiCad BOM export failed (exit {r.returncode}): {r.stderr[-1000:]}")
    groups = {}
    with open(out, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            prefix = re.match(r"[A-Za-z]*", row["Reference"]).group().upper()
            groups.setdefault(KINDS.get(prefix, "Other"), []).append({
                "refs": row["Reference"], "qty": row["Qty"], "value": row["Value"],
                "footprint": row["Footprint"].split(":")[-1], "lcsc": row["LCSC"] or row["LCSC Part"],
                "mpn": row["MPN"] or row["Manufacturer Part Number"]})
    ai.LOGGER.info("Project parts loading completed: categories=%s parts=%s",
                   len(groups), sum(len(parts) for parts in groups.values()))
    return groups

def query_for(p):
    if p.supplier == "LCSC" and p.lcsc:
        return p.lcsc
    size = re.search(r"(?<!\d)(0201|0402|0603|0805|1206|1210)(?!\d)", p.footprint)
    passive = {"Resistors": "resistor", "Capacitors": "capacitor"}.get(p.kind, "")
    return p.mpn or " ".join(x for x in (p.value, size.group() if size else "", passive) if x)

def find_equivalent(project, p):
    if p.kind in ("Resistors", "Capacitors"):  # no AI: search by value and size
        return suppliers.search(p.supplier, query_for(p.model_copy(update={"mpn": "", "lcsc": ""})))
    if not p.mpn and p.lcsc:  # the AI knows part numbers, not LCSC codes
        p = p.model_copy(update={"mpn": core.lookup_lcsc(p.lcsc)["mpn"]})
    current = suppliers.search(p.supplier, query_for(p))[:1] if p.mpn else []
    task = {"mpn": p.mpn, "lcsc": p.lcsc, "value": p.value, "footprint": p.footprint,
            "supplier": p.supplier, "constraint": p.note}
    _, answer = core._read_only(
        project, lambda: ai.structured(project, task, PROMPT, operation="Find supplier equivalents"))
    found = [{**r, "mpn": f"Current: {r['mpn']}"} for r in current]
    for alt in (answer.get("alternatives") or [])[:3]:
        if not isinstance(alt, dict) or not alt.get("mpn"):
            continue
        mpn = str(alt["mpn"]).strip()
        match = next((r for r in suppliers.search(p.supplier, mpn) if r["mpn"].upper() == mpn.upper()), None)
        record = match or {"mpn": mpn, "description": f"No exact match at {p.supplier}", "params": {}}
        found.append({**record, "pros": str(alt.get("pros", "")), "cons": str(alt.get("cons", ""))})
    return found

def evaluate_part(project, p):
    """Return a read-only, project-scoped fit assessment for one supplier candidate."""
    task = {
        "target": {
            "references": p.references,
            "value": p.value,
            "footprint": p.footprint,
            "component_kind": p.kind,
            "current_mpn": p.current_mpn,
            "current_lcsc": p.current_lcsc,
        },
        "candidate": {
            "supplier": p.supplier,
            "sku": p.sku,
            "mpn": p.mpn,
            "manufacturer": p.maker,
            "description": p.description,
            "package": p.footprint,
            "catalog_parameters": p.params,
            "catalog_stock": p.stock,
            "catalog_price": p.price,
        },
        "operator_constraints": p.note,
        "rules": ["Read the selected KiCad project only.", "Do not modify the schematic or PCB.",
                  "Do not invent electrical ratings or equivalence."],
    }
    _, result = core._read_only(
        project,
        lambda: ai.structured(project, task, EVALUATE_PROMPT, operation="Evaluate project part candidate"),
    )
    return result

def build_router(require_project):
    router = APIRouter()

    def guard(work):
        try:
            return work()
        except HTTPException:
            raise
        except ValueError as error:
            ai.LOGGER.warning("Invalid project-parts request: %s", error)
            raise HTTPException(400, str(error)) from error
        except Exception as error:
            ai.LOGGER.exception("Workbench request failed")
            raise HTTPException(502, f"{type(error).__name__}: {error}") from error

    @router.get("/api/suppliers")
    def list_suppliers():
        return suppliers.configured()

    @router.get("/api/project/parts")
    def parts():
        return guard(lambda: {"groups": project_parts(require_project())})

    @router.post("/api/supplier/search")
    def supplier_search(p: PartRequest):
        return guard(lambda: {"parts": suppliers.search(p.supplier, query_for(p))[:4]})

    @router.post("/api/equivalent")
    def equivalent(p: PartRequest):
        return guard(lambda: {"parts": find_equivalent(require_project(), p)[:4]})

    @router.post("/api/part/evaluate")
    def evaluate(p: PartRequest):
        return guard(lambda: {"evaluation": evaluate_part(require_project(), p)})

    @router.post("/api/report")
    def report(request: ReportRequest):
        def work():
            project = require_project()
            _, result = core._read_only(project, lambda: ai.structured(
                project, {"topic": request.topic}, REPORT_PROMPT, operation=request.topic))
            return {"report": result}
        return guard(work)

    return router