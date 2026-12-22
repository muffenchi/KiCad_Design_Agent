"""Local FastAPI web application for the KiCad Design Agent."""
import os
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import ai
import core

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
}


class ProjectOpenRequest(BaseModel):
    path: str = Field(max_length=1000)
    password: str = ""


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


state = RuntimeState()
app = FastAPI(title="KiCad Design Agent", version="0.2.0")
app.mount("/web", StaticFiles(directory=WEB_DIR), name="web")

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
    state.spec = {**DEFAULT_SPEC, **(core.load(core.state(project) / "design_spec.yaml", {}) or {})}
    if not state.spec.get("name"):
        state.spec["name"] = project.name
    saved_bom = core.load(core.state(project) / "approved_bom.json", [])
    state.bom = saved_bom if isinstance(saved_bom, list) else []


def _require_project() -> Path:
    if state.project is None:
        raise HTTPException(status_code=409, detail="Open or create a KiCad project first.")
    return state.project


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
    project = _require_project()
    message = request.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="Enter a message.")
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
    try:
        float(spec.get("max_current_a") or 0)
    except (TypeError, ValueError) as error:
        raise ValueError("Max current must be a number.") from error
    features = spec.get("features", [])
    if isinstance(features, str):
        spec["features"] = [item.strip() for item in features.splitlines() if item.strip()]
    elif not isinstance(features, list) or any(not isinstance(item, str) for item in features):
        raise ValueError("Features must be a list of text items.")
    return spec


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
