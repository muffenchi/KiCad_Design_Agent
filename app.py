"""Local FastAPI web application for the KiCad Design Agent."""
import os
import re
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import ai
import core
import Workbench as workbench

APP_DIR = Path(__file__).resolve().parent
WEB_DIR = APP_DIR / "web"
DEFAULT_SPEC = {
    "name": "",
    "board_mm": "50 x 40",
    "mounting": "4 x M3",
    "rails": "5V, 3V3",
    "max_current_a": "1",
    "interfaces": "USB, I2C",
    "layers": "2",
    "min_trace_space_mm": "0.15 / 0.15",
    "via_mm": "0.3 / 0.6",
    "fab": "JLCPCB PCBA",
    "quantity": "5",
    "budget_usd": "",
    "features": [],
    "layer_names": ["F.Cu", "B.Cu"],
    "board_thickness_mm": "",
    "min_track_clearance_mm": "",
    "min_track_width_mm": "",
    "min_drill_diameter_mm": "",
}


class ProjectOpenRequest(BaseModel):
    path: str = Field(max_length=1000)
    password: str = ""


class FolderBrowseRequest(BaseModel):
    initial_dir: str = Field(default="", max_length=1000)


class ProjectCreateRequest(BaseModel):
    path: str = Field(max_length=1000)
    name: str = Field(max_length=120)
    password: str = ""


class MessageRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)


class PartsSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=300)
    package: str = Field(default="", max_length=100)


class PartSelectRequest(BaseModel):
    identifier: str = Field(max_length=100)
    role: str = Field(min_length=1, max_length=100)
    note: str = Field(default="", max_length=500)


class CompareRequest(BaseModel):
    identifiers: list[str] = Field(min_length=2, max_length=6)


class PartDecisionRequest(BaseModel):
    action: str = Field(pattern="^(use|update_schematic)$")
    references: str = Field(min_length=1, max_length=300)
    target_value: str = Field(default="", max_length=200)
    target_footprint: str = Field(default="", max_length=200)
    component_kind: str = Field(default="", max_length=100)
    current_mpn: str = Field(default="", max_length=200)
    current_lcsc: str = Field(default="", max_length=120)
    supplier: str = Field(min_length=1, max_length=40)
    sku: str = Field(default="", max_length=120)
    mpn: str = Field(min_length=1, max_length=200)
    note: str = Field(default="", max_length=500)


class CommunicationDecisionRequest(BaseModel):
    decision: str = Field(pattern="^(send|cancel)$")
    task_yaml: str = Field(default="", max_length=50_000)


class SpecRequest(BaseModel):
    spec: dict[str, Any]


class WorkflowRequest(BaseModel):
    action: str
    mode: str = "review"
    confirm: bool = False


class UndoRequest(BaseModel):
    confirm: bool = False


class RuntimeState:
    def __init__(self):
        self.project: Path | None = None
        self.mode = "review"
        self.spec: dict[str, Any] = dict(DEFAULT_SPEC)
        self.bom: list[dict[str, Any]] = []
        self.session_id: str | None = None
        self.extracted_project: dict[str, Any] = {}


state = RuntimeState()
app = FastAPI(title="KiCad Design Agent", version="0.2.0")
app.mount("/web", StaticFiles(directory=WEB_DIR), name="web")

class ApiRunLoggingMiddleware:
    def __init__(self, application):
        self.application = application

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if (scope.get("type") != "http" or not path.startswith("/api/")
                or path in {"/api/status", "/api/communication", "/api/activity"}
                or path.startswith("/api/communication/")):
            await self.application(scope, receive, send)
            return

        method = scope.get("method", "UNKNOWN")
        action = f"{method} {path}"
        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        review_token = ai.set_operator_review_required(headers.get(b"x-ai-review") == b"true")
        status_code = None

        async def logged_send(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
            await send(message)

        try:
            with ai.run_log(action, state.project) as run_id:
                ai.LOGGER.info("HTTP request started: run_id=%s method=%s path=%s",
                               run_id, method, path)
                await self.application(scope, receive, logged_send)
                ai.LOGGER.info("HTTP response sent: run_id=%s status=%s",
                               run_id, status_code)
        finally:
            ai.reset_operator_review_required(review_token)


app.add_middleware(ApiRunLoggingMiddleware)

@app.middleware("http")
async def protect_local_api(request, call_next):
    host = request.url.hostname
    if host not in {"127.0.0.1", "localhost", "::1"}:
        return JSONResponse(status_code=400, content={"detail": "This application accepts loopback connections only."})
    if request.method not in {"GET", "HEAD", "OPTIONS"} \
            and request.headers.get("x-kicad-agent") != "local-ui":
        return JSONResponse(status_code=403, content={"detail": "Missing local application request header."})
    return await call_next(request)


@app.get("/")
def home():
    return FileResponse(WEB_DIR / "index.html")

@app.get("/health")
def health():
    return {"status": "ok"}

@app.get("/favicon.ico")
def favicon():
    return FileResponse(WEB_DIR / "favicon.svg", media_type="image/svg+xml")


def _activate_project(project: Path):
    state.project = project
    state.mode = "review"
    state.session_id = None
    saved_spec = core.load(core.state(project) / "design_spec.yaml", {}) or {}
    state.spec = {**DEFAULT_SPEC, **saved_spec}
    state.extracted_project = workbench.extract_project_spec(project)
    board = state.extracted_project.get("board", {})
    if "board_mm" not in saved_spec and board.get("width_mm") and board.get("height_mm"):
        state.spec["board_mm"] = f"{board['width_mm']:g} x {board['height_mm']:g}"
    if "layers" not in saved_spec and state.extracted_project.get("copper_layers"):
        state.spec["layers"] = str(len(state.extracted_project["copper_layers"]))
    if "layer_names" not in saved_spec and state.extracted_project.get("copper_layers"):
        state.spec["layer_names"] = state.extracted_project["copper_layers"]
    for key in ("thickness_mm", "min_track_clearance_mm", "min_track_width_mm",
                "min_drill_diameter_mm"):
        spec_key = "board_thickness_mm" if key == "thickness_mm" else key
        if spec_key not in saved_spec and board.get(key) is not None:
            state.spec[spec_key] = board[key]
    if not state.spec.get("name"):
        state.spec["name"] = project.name
    saved_bom = core.load(core.state(project) / "approved_bom.json", [])
    state.bom = saved_bom if isinstance(saved_bom, list) else []


def _require_project() -> Path:
    if state.project is None:
        raise HTTPException(status_code=409, detail="Open or create a KiCad project first.")
    return state.project


def _is_new_project_request(message: str) -> bool:
    text = message.casefold()
    creation_verb = r"\b(create|make|start|initialize|set\s+up|build)\b"
    new_project = re.search(r"\b(new|another|fresh|empty)\s+(?:(?:kicad|pcb)\s+)?project\b", text)
    explicit_project = re.search(r"\b(create|initialize|set\s+up)\b.{0,30}\bproject\b", text)
    return bool((new_project and re.search(creation_verb, text)) or explicit_project)


app.include_router(workbench.build_router(_require_project))


@app.get("/api/activity")
def get_activity():
    return ai.activity()


@app.get("/api/communication")
def get_communication():
    history = ai.communication_history()
    return {
        "pending": ai.pending_communication(),
        "history": history[-12:],
    }


@app.post("/api/communication/{request_id}")
def decide_communication(request_id: str, request: CommunicationDecisionRequest):
    try:
        return ai.resolve_communication(request_id, request.decision, request.task_yaml)
    except Exception as error:
        _error("communication_review", error)


@app.post("/api/project/spec/refresh")
def refresh_project_spec():
    project = _require_project()
    try:
        state.extracted_project = workbench.extract_project_spec(project)
        board = state.extracted_project.get("board", {})
        if board.get("width_mm") is not None and board.get("height_mm") is not None:
            state.spec["board_mm"] = f"{board['width_mm']:g} x {board['height_mm']:g}"
        if state.extracted_project.get("copper_layers"):
            state.spec["layers"] = str(len(state.extracted_project["copper_layers"]))
            state.spec["layer_names"] = state.extracted_project["copper_layers"]
        for key in ("thickness_mm", "min_track_clearance_mm", "min_track_width_mm",
                    "min_drill_diameter_mm"):
            spec_key = "board_thickness_mm" if key == "thickness_mm" else key
            if board.get(key) is not None:
                state.spec[spec_key] = board[key]
        return {"spec": state.spec, "extracted_project": state.extracted_project}
    except Exception as error:
        _error("project_spec_refresh", error)


def _gates(project: Path):
    spec_locked = core.approved(project, "spec", state.spec)
    bom_approved = core.approved(project, "bom", state.spec, state.bom)
    return {
        "spec_locked": spec_locked,
        "bom_approved": bom_approved,
        "apply_ready": spec_locked and bom_approved and state.mode != "review",
    }


def _status_payload():
    project = state.project
    return {
        "project": str(project) if project else None,
        "mode": state.mode,
        "spec": state.spec,
        "extracted_project": state.extracted_project,
        "bom": state.bom,
        "gates": _gates(project) if project else {
            "spec_locked": False, "bom_approved": False, "apply_ready": False,
        },
        "ai": ai.check(project),
    }


def _error(action: str, error: Exception):
    ai.LOGGER.exception("Web operation failed: action=%s", action)
    if isinstance(error, ValueError):
        raise HTTPException(status_code=400, detail=str(error)) from error
    if isinstance(error, LookupError):
        raise HTTPException(status_code=404, detail=str(error)) from error
    if isinstance(error, RuntimeError):
        message = str(error)
        code = 409 if any(gate in message for gate in
                          ("gate:", "Review mode", "Create an empty KiCad project")) else 502
        raise HTTPException(status_code=code, detail=message) from error
    raise HTTPException(status_code=502, detail=f"{type(error).__name__}: {error}") from error


@app.get("/api/status")
def get_status():
    return _status_payload()

@app.post("/api/project/browse")
def browse_project(request: FolderBrowseRequest):
    initial_dir = Path(request.initial_dir).expanduser() if request.initial_dir.strip() else None
    if initial_dir is None or not initial_dir.is_dir():
        project_root = Path.home() / "Documents" / "KiCad" / "project"
        initial_dir = project_root if project_root.is_dir() else Path.home()
    root = None
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        root.update()
        selected = filedialog.askdirectory(
            title="Select KiCad project folder",
            initialdir=str(initial_dir),
            mustexist=True,
        )
        return {"path": selected}
    except Exception as error:
        ai.LOGGER.exception("Native project folder picker failed")
        raise HTTPException(
            status_code=503,
            detail=f"Could not open the system folder picker: {type(error).__name__}: {error}",
        ) from error
    finally:
        if root is not None:
            root.destroy()


@app.post("/api/project/open")
def open_project(request: ProjectOpenRequest):
    if not request.path.strip():
        raise HTTPException(status_code=400, detail="Enter the existing KiCad project directory.")
    project = Path(request.path).expanduser().resolve()
    if not project.is_dir():
        raise HTTPException(status_code=400, detail="Select an existing project directory.")
    if request.password:
        ai.configure_auth(request.password)
    _activate_project(project)
    return _status_payload()


@app.post("/api/project/create")
def create_project(request: ProjectCreateRequest):
    if not request.path.strip():
        raise HTTPException(status_code=400, detail="Enter the new KiCad project directory.")
    project = Path(request.path).expanduser().resolve()
    if request.password:
        ai.configure_auth(request.password)
    try:
        core.create_project(project, request.name)
    except Exception as error:
        _error("create_project", error)
    _activate_project(project)
    return _status_payload()


@app.post("/api/message")
def send_message(request: MessageRequest):
    message = request.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="Enter a message.")
    if _is_new_project_request(message):
        return {
            "action": "create_project",
            "message": (
                "I can initialize a blank KiCad project. Choose a new or empty destination "
                "folder and enter the project name in the New project panel. Click "
                "\"Create with Copper\" and confirm to start; the project is not created until then."
            ),
        }
    project = _require_project()
    try:
        session_id, intent = core.classify_message(project, message, state.session_id)
        state.session_id = session_id
        action = intent["action"]
        if action == "answer":
            return {"action": action, "message": intent["response"], "parts": []}

        if action == "design_request":
            return {
                "action": action,
                "message": "Review the proposed request, adjust the spec, then lock it before planning.",
                "intent": intent,
                "parts": [],
            }

        if action == "alternatives":
            next_session, suggestions = core.suggest_alternatives(
                project, intent.get("query", ""), state.session_id)
            state.session_id = next_session
            proposed = suggestions.get("alternatives", [])
            candidates = []
            unresolved = []
            if not isinstance(proposed, list):
                raise RuntimeError("The AI returned an invalid alternatives list.")
            for candidate in proposed[:8]:
                if not isinstance(candidate, dict) or not candidate.get("identifier"):
                    continue
                try:
                    part = core.lookup_lcsc(candidate["identifier"])
                    part["alternative_reason"] = str(candidate.get("reason", ""))
                    candidates.append(part)
                except LookupError:
                    unresolved.append({
                        "identifier": str(candidate["identifier"]),
                        "alternative_reason": str(candidate.get("reason", "")),
                        "catalog_match": False,
                    })
            summary = suggestions.get("recommendation", "Review each candidate's datasheet before substitution.")
            if candidates:
                next_session, review = core.review_parts(
                    project, message, candidates, state.session_id)
                state.session_id = next_session
                candidates = _annotate_parts(candidates, review)
                summary = review.get("recommendation", summary)
            return {"action": action, "message": summary, "parts": candidates,
                    "unresolved": unresolved, "intent": intent}

        query = intent.get("query", "").strip()
        if not query:
            raise RuntimeError("The AI did not provide a part search query.")
        candidates = core.search_lcsc(query, intent.get("package", ""))
        if not candidates:
            return {"action": action, "message": "No LCSC catalog results matched that request.",
                    "parts": [], "intent": intent}
        next_session, review = core.review_parts(project, message, candidates, state.session_id)
        state.session_id = next_session
        return {"action": action, "message": review.get("recommendation", ""),
                "parts": _annotate_parts(candidates, review), "intent": intent}
    except HTTPException:
        raise
    except Exception as error:
        _error("message", error)


def _annotate_parts(parts, review):
    ranked = review.get("ranked_lcsc", [])
    notes = review.get("notes", {})
    if not isinstance(ranked, list) or not isinstance(notes, dict):
        raise RuntimeError("The AI returned an invalid part comparison.")
    order = {str(identifier).upper(): index for index, identifier in enumerate(ranked, start=1)}
    for part in parts:
        lcsc = part["lcsc"].upper()
        part["rank"] = order.get(lcsc, len(order) + 1)
        part["rank_count"] = len(order)
        part["ai_note"] = str(notes.get(part["lcsc"], notes.get(lcsc, "")))
    return sorted(parts, key=lambda part: (part["rank"], not part["basic"], -(part["stock"] or 0)))


@app.post("/api/parts/search")
def search_parts(request: PartsSearchRequest):
    try:
        query = request.query.strip()
        if not query:
            raise ValueError("Enter a part number or search term.")
        parts = core.search_lcsc(query, request.package.strip())
        return {"parts": parts}
    except Exception as error:
        _error("parts_search", error)


@app.post("/api/parts/compare")
def compare_parts(request: CompareRequest):
    project = _require_project()
    try:
        identifiers = list(dict.fromkeys(item.strip() for item in request.identifiers if item.strip()))
        if len(identifiers) < 2:
            raise ValueError("Select at least two parts to compare.")
        parts = [core.lookup_lcsc(identifier) for identifier in identifiers]
        next_session, review = core.review_parts(
            project, "Compare these selected parts and explain relevant differences.", parts, state.session_id)
        state.session_id = next_session
        return {"parts": _annotate_parts(parts, review),
                "message": review.get("recommendation", "")}
    except Exception as error:
        _error("parts_compare", error)


@app.post("/api/bom")
def add_bom_part(request: PartSelectRequest):
    project = _require_project()
    try:
        role = request.role.strip()
        if not role:
            raise ValueError("Enter a role for the part.")
        part = {"role": role, **core.lookup_lcsc(request.identifier), "note": request.note.strip()}
        state.bom = [entry for entry in state.bom if entry.get("role") != role] + [part]
        return {"bom": state.bom, "gates": _gates(project)}
    except Exception as error:
        _error("bom_add", error)


@app.delete("/api/bom/{role}")
def remove_bom_part(role: str):
    project = _require_project()
    state.bom = [part for part in state.bom if part.get("role") != role]
    return {"bom": state.bom, "gates": _gates(project)}


def _validate_spec(spec):
    required = ("name", "board_mm", "rails", "layers")
    for key in required:
        if not str(spec.get(key, "")).strip():
            raise ValueError(f"Fill in: {key}")
    if not str(spec["layers"]).isdigit():
        raise ValueError("Layers must be a whole number.")
    layer_names = spec.get("layer_names", [])
    if isinstance(layer_names, str):
        layer_names = [item.strip() for item in layer_names.split(",") if item.strip()]
    if not isinstance(layer_names, list) or any(not isinstance(item, str) or not item.strip()
                                                 for item in layer_names):
        raise ValueError("Layer names must be a list of non-empty names.")
    if layer_names and len(layer_names) != int(spec["layers"]):
        raise ValueError("Copper layer names must match the copper layer count.")
    spec["layer_names"] = layer_names
    dimension = re.fullmatch(
        r"\s*(\d+(?:\.\d+)?)\s*[xX×]\s*(\d+(?:\.\d+)?)\s*", str(spec["board_mm"]))
    if not dimension or float(dimension.group(1)) <= 0 or float(dimension.group(2)) <= 0:
        raise ValueError("Board dimensions must be two positive numbers, for example 50 x 40.")
    try:
        float(spec.get("max_current_a") or 0)
    except (TypeError, ValueError) as error:
        raise ValueError("Max current must be a number.") from error
    features = spec.get("features", [])
    if isinstance(features, str):
        spec["features"] = [item.strip() for item in features.splitlines() if item.strip()]
    elif not isinstance(features, list) or any(not isinstance(item, str) for item in features):
        raise ValueError("Features must be a list of text items.")
    for key in ("board_thickness_mm", "min_track_clearance_mm", "min_track_width_mm",
                "min_drill_diameter_mm"):
        if spec.get(key) not in (None, ""):
            try:
                if float(spec[key]) <= 0:
                    raise ValueError
            except (TypeError, ValueError) as error:
                raise ValueError(f"{key} must be a positive number.") from error
    return spec


def _find_supplier_candidate(supplier, sku, mpn):
    query = sku.strip() or mpn.strip()
    matches = workbench.suppliers.search(supplier, query)
    wanted_sku = sku.strip().casefold()
    wanted_mpn = mpn.strip().casefold()
    candidate = next((part for part in matches
                      if (wanted_sku and str(part.get("sku", "")).casefold() == wanted_sku)
                      or (wanted_mpn and str(part.get("mpn", "")).casefold() == wanted_mpn)), None)
    if not candidate:
        raise LookupError(f"No exact {supplier} catalog result found for {query}.")
    return candidate


@app.post("/api/part/decision")
def decide_part(request: PartDecisionRequest):
    project = _require_project()
    references = [ref.upper() for ref in re.split(r"[\s,;]+", request.references.strip()) if ref]
    if not references or any(not re.fullmatch(r"[A-Z]+\d+[A-Z]?", ref) for ref in references):
        raise HTTPException(status_code=400, detail="Provide valid schematic reference designators, such as U3 or R1.")
    try:
        candidate = _find_supplier_candidate(request.supplier, request.sku, request.mpn)
        evaluation = None
        if request.action == "use":
            evaluation = workbench.evaluate_part(project, workbench.PartRequest(
                supplier=request.supplier,
                sku=str(candidate.get("sku") or request.sku),
                mpn=str(candidate.get("mpn") or request.mpn),
                maker=str(candidate.get("maker") or ""),
                description=str(candidate.get("description") or ""),
                value=request.target_value,
                footprint=str(candidate.get("package") or request.target_footprint),
                kind=request.component_kind,
                note=request.note,
                references=", ".join(references),
                current_mpn=request.current_mpn,
                current_lcsc=request.current_lcsc,
                price=candidate.get("price"),
                stock=candidate.get("stock"),
                url=str(candidate.get("url") or ""),
                datasheet=str(candidate.get("datasheet") or ""),
                params=candidate.get("params") or {},
            ))
        refs = ", ".join(references)
        role = f"{'replace' if request.action == 'update_schematic' else 'selected'}:{','.join(references)}"
        bom_part = {
            "role": role,
            "supplier": request.supplier,
            "sku": str(candidate.get("sku") or request.sku),
            "mpn": str(candidate.get("mpn") or request.mpn),
            "lcsc": str(candidate.get("sku") or request.sku) if request.supplier.casefold() == "lcsc" else "",
            "package": str(candidate.get("package") or request.target_footprint),
            "note": "; ".join(item for item in (
                request.target_value,
                request.note.strip(),
                "" if request.action == "update_schematic" else f"Selected for consideration at {refs}",
            ) if item),
        }
        if request.action == "update_schematic":
            bom_part["references"] = references
            feature = (
                f"Replace schematic reference(s) {refs} ({request.target_value or 'existing part'}) "
                f"with {bom_part['mpn']} from {request.supplier} (supplier SKU {bom_part['sku']}). "
                "Preserve wiring and update the PCB footprint/annotation as needed; stop and ask if compatibility is uncertain."
            )
            features = state.spec.get("features", [])
            if isinstance(features, str):
                features = [item.strip() for item in features.splitlines() if item.strip()]
            if not isinstance(features, list):
                raise ValueError("The project spec features field must be a list.")
            state.spec["features"] = features
            if feature not in features:
                features.append(feature)
            state.mode = "upgrade"
        state.bom = [entry for entry in state.bom if entry.get("role") != role] + [bom_part]
        response = {"bom": state.bom, "gates": _gates(project)}
        if request.action == "update_schematic":
            response.update({
                "spec": state.spec,
                "mode": state.mode,
                "message": "Replacement staged only. Review and lock the spec, approve the draft BOM, then propose a plan before applying.",
            })
        else:
            response["evaluation"] = evaluation
            response["message"] = (
                f"{request.mpn} was reviewed for {refs} and staged in the draft BOM. "
                "No KiCad files were changed."
            )
        return response
    except Exception as error:
        _error("part_decision", error)


@app.put("/api/spec")
def lock_spec(request: SpecRequest):
    project = _require_project()
    try:
        state.spec = _validate_spec(request.spec)
        core.save(core.state(project) / "design_spec.yaml", state.spec)
        core.approve(project, "spec", state.spec)
        return {"spec": state.spec, "gates": _gates(project)}
    except Exception as error:
        _error("spec_lock", error)


@app.post("/api/bom/approve")
def approve_bom():
    project = _require_project()
    if not state.bom or not core.approved(project, "spec", state.spec):
        raise HTTPException(status_code=409, detail="Lock the current spec and add at least one part first.")
    core.save(core.state(project) / "approved_bom.json", state.bom)
    core.approve(project, "bom", state.spec, state.bom)
    return {"bom": state.bom, "gates": _gates(project)}


@app.post("/api/workflow/run")
def run_workflow(request: WorkflowRequest):
    project = _require_project()
    if request.action not in {"plan", "apply"}:
        raise HTTPException(status_code=400, detail="Action must be plan or apply.")
    if request.mode not in {"review", "design", "upgrade"}:
        raise HTTPException(status_code=400, detail="Mode must be review, design, or upgrade.")
    if request.action == "apply" and not request.confirm:
        raise HTTPException(status_code=400, detail="Confirm the project edit before applying.")
    state.mode = request.mode
    try:
        report = core.execute(project, request.action, request.mode, state.spec, list(state.bom))
        return {"report": report, "gates": _gates(project)}
    except Exception as error:
        _error("workflow_run", error)


@app.post("/api/workflow/verify")
def verify_project():
    project = _require_project()
    try:
        return {"report": core.verify(project)}
    except Exception as error:
        _error("verify", error)


@app.post("/api/workflow/undo")
def undo_apply(request: UndoRequest):
    project = _require_project()
    if not request.confirm:
        raise HTTPException(status_code=400, detail="Confirm restoring the previous snapshot.")
    snapshot = core.load(core.state(project) / "undo.json", None)
    if not snapshot:
        raise HTTPException(status_code=409, detail="There is no apply snapshot to restore.")
    try:
        core.restore(project, snapshot)
        return {"restored_from": snapshot}
    except Exception as error:
        _error("undo", error)


if __name__ == "__main__":
    uvicorn.run("app:app", host="127.0.0.1",
                port=int(os.environ.get("KICAD_AGENT_PORT", "8000")), reload=False)