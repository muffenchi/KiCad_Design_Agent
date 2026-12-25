"""The only module that talks to the AI. App -> AI: task.yaml. AI -> app: reply.yaml."""
import logging
import os, re
import sys
import threading
import contextvars
import time
import uuid
from collections import deque
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
import httpx
import yaml

URL = os.environ.get("OPENCODE_URL", "http://127.0.0.1:4096")
SERVER_USERNAME = os.environ.get("OPENCODE_SERVER_USERNAME", "opencode")
SERVER_PASSWORD = os.environ.get("OPENCODE_SERVER_PASSWORD", "")
if sys.platform == "win32":
    _state_dir = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    _state_dir /= "KiCadDesignAgent"
else:
    _state_dir = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    _state_dir /= "kicad-design-agent"
LOG_PATH = _state_dir / "app.log"
RUN_LOG_DIR = Path(__file__).resolve().parent / "logs"
_ACTIVE_RUN_ID = contextvars.ContextVar("kicad_design_agent_run_id", default=None)
_OPERATOR_REVIEW = contextvars.ContextVar("kicad_design_agent_operator_review", default=False)
_COMMUNICATION_LOCK = threading.Lock()
_COMMUNICATION_PENDING = {}
_COMMUNICATION_HISTORY = deque(maxlen=40)
ACTIVITY = {"session": None, "stage": "idle", "started": 0, "ended": 0, "error": "", "prompt": ""}
COMMUNICATION_TIMEOUT_SECONDS = 1800
LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
LOGGER = logging.getLogger("kicad_design_agent")
if not LOGGER.handlers:
    _handler = RotatingFileHandler(LOG_PATH, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    _handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOGGER.addHandler(_handler)
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False

def _safe_url(url):
    parts = urlsplit(url)
    if not parts.hostname:
        return "<invalid URL>"
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    try:
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        port = ""
    return urlunsplit((parts.scheme, host + port, parts.path, "", ""))

LOGGER.info("Diagnostic logging initialized: log_file=%s opencode_url=%s", LOG_PATH, _safe_url(URL))

class _RunLogFilter(logging.Filter):
    def __init__(self, run_id):
        super().__init__()
        self.run_id = run_id

    def filter(self, record):
        return _ACTIVE_RUN_ID.get() == self.run_id

@contextmanager
def run_log(action, project=None):
    """Write one API operation and its AI communication stages to a separate log."""
    RUN_LOG_DIR.mkdir(parents=True, exist_ok=True)
    run_id = uuid.uuid4().hex[:12]
    safe_action = re.sub(r"[^A-Za-z0-9_.-]+", "-", action).strip("-.")[:48] or "request"
    log_path = RUN_LOG_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}-{run_id}-{safe_action}.log"
    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    handler.addFilter(_RunLogFilter(run_id))
    token = _ACTIVE_RUN_ID.set(run_id)
    LOGGER.addHandler(handler)
    started = time.monotonic()
    LOGGER.info("RUN START id=%s action=%s project=%s log_file=%s",
                run_id, action, str(Path(project).resolve()) if project else "<not selected>", log_path)
    try:
        yield run_id
    except Exception:
        LOGGER.exception("RUN FAILED id=%s action=%s", run_id, action)
        raise
    else:
        LOGGER.info("RUN FINISHED id=%s action=%s elapsed_seconds=%.3f",
                    run_id, action, time.monotonic() - started)
    finally:
        LOGGER.removeHandler(handler)
        handler.close()
        _ACTIVE_RUN_ID.reset(token)

def set_operator_review_required(required):
    """Require UI review for AI calls made during this request."""
    return _OPERATOR_REVIEW.set(required)

def reset_operator_review_required(token):
    _OPERATOR_REVIEW.reset(token)

def operator_review_required():
    return _OPERATOR_REVIEW.get()

def pending_communication():
    with _COMMUNICATION_LOCK:
        entries = reversed(tuple(_COMMUNICATION_PENDING.values()))
        item = next((entry for entry in entries if entry["record"]["status"] == "awaiting"), None)
        if item is None:
            item = next((entry for entry in reversed(tuple(_COMMUNICATION_PENDING.values()))
                         if entry["record"]["status"] == "sent"), None)
        return dict(item["record"]) if item else None

def communication_history():
    with _COMMUNICATION_LOCK:
        return [dict(record) for record in _COMMUNICATION_HISTORY]

def resolve_communication(request_id, decision, task_yaml=""):
    """Approve an edited YAML task or cancel the waiting AI request."""
    with _COMMUNICATION_LOCK:
        pending = _COMMUNICATION_PENDING.get(request_id)
        if not pending or pending["record"]["status"] != "awaiting":
            raise LookupError("This AI request is no longer waiting for review.")
        record = pending["record"]
        if decision == "cancel":
            record["status"] = "cancelled"
            pending["event"].set()
            return dict(record)
        if decision != "send":
            raise ValueError("Decision must be send or cancel.")
        if not task_yaml.strip() or len(task_yaml) > 50_000:
            raise ValueError("The edited YAML task must be between 1 and 50000 characters.")
        try:
            task = yaml.safe_load(task_yaml)
        except yaml.YAMLError as error:
            raise ValueError(f"Invalid YAML: {error}") from error
        if not isinstance(task, dict):
            raise ValueError("The AI task must be a YAML mapping.")
        immutable = {"action", "mode", "project", "rules"}
        original = pending["original_task"]
        for key in immutable:
            if task.get(key) != original.get(key):
                raise ValueError(f"The '{key}' control field cannot be changed in the inspector.")
        normalized = yaml.safe_dump(task, sort_keys=False, allow_unicode=True)
        record["task_yaml"] = normalized
        record["status"] = "sent"
        record["sent_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        pending["approved_task"] = task
        pending["event"].set()
        return dict(record)

def _review_task(task, operation):
    """Pause structured AI work until the operator approves or edits its YAML input."""
    if not _OPERATOR_REVIEW.get():
        return task, None
    request_id = uuid.uuid4().hex[:12]
    record = {
        "id": request_id,
        "operation": operation,
        "status": "awaiting",
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "task_yaml": yaml.safe_dump(task, sort_keys=False, allow_unicode=True),
        "response": "",
        "error": "",
    }
    pending = {"record": record, "original_task": dict(task),
               "approved_task": None, "event": threading.Event()}
    with _COMMUNICATION_LOCK:
        _COMMUNICATION_PENDING[request_id] = pending
        _COMMUNICATION_HISTORY.append(record)
    LOGGER.info("AI communication awaiting operator review: request_id=%s operation=%s",
                request_id, operation)
    if not pending["event"].wait(COMMUNICATION_TIMEOUT_SECONDS):
        with _COMMUNICATION_LOCK:
            record["status"] = "timed_out"
            _COMMUNICATION_PENDING.pop(request_id, None)
        raise TimeoutError("Timed out waiting for the operator to review the AI request.")
    if record["status"] == "cancelled":
        with _COMMUNICATION_LOCK:
            _COMMUNICATION_PENDING.pop(request_id, None)
        raise RuntimeError("AI request cancelled by the operator.")
    LOGGER.info("AI communication approved by operator: request_id=%s operation=%s",
                request_id, operation)
    return pending["approved_task"], request_id

def _finish_communication(request_id, *, response="", error=""):
    if not request_id:
        return
    with _COMMUNICATION_LOCK:
        pending = _COMMUNICATION_PENDING.pop(request_id, None)
        if not pending:
            return
        record = pending["record"]
        record["response"] = response
        record["error"] = error
        record["status"] = "failed" if error else "completed"
        record["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

REPLY_FORMAT = """
# Reply with YAML only, no prose, quoting every string, with exactly these keys:
# status: ok or blocked
# summary: at most 3 lines
# plan: []
# files_changed: []
# open_questions: []
# next_gate: ""
"""

INTENT_PROMPT = """Classify the user's latest request for a KiCad design assistant.
Return exactly one YAML mapping and no markdown fences. Choose action:
- answer: answer a general question or discuss the selected project
- search_parts: find parts from the supplied LCSC catalog
- alternatives: find equivalent/alternative parts for a named part
- design_request: describe a new design or a requested project upgrade
Use only fields action, response, query, package, role, mode, feature_request, constraints.
For action=answer, give a concise direct response in response.
For search_parts or alternatives, set query to the part name/number or search terms,
package when known, and role when the intended circuit role is known.
For design_request, choose mode design or upgrade, describe the requested work in
feature_request, and preserve explicit engineering constraints in constraints.
Do not claim catalog facts, project inspection, or completed file changes.
"""

PART_REVIEW_PROMPT = """Evaluate the supplied LCSC catalog candidates for the user's request.
Return one YAML mapping, no markdown fences, with exactly these keys:
recommendation: concise comparison and caveats
ranked_lcsc: list of LCSC numbers ordered best fit first, using only supplied candidates
notes: mapping of LCSC number to concise suitability note
Base technical suitability only on the supplied data and user's stated criteria.
Do not invent electrical ratings, datasheet facts, or stock/price details.
"""

ALTERNATIVES_PROMPT = """Find alternatives to the referenced electronic component.
Use the project's Copper KiCad parts_alternatives MCP tool when it is available.
Return one YAML mapping, no markdown fences, with exactly these keys:
recommendation: concise summary and any limitations
alternatives: list of mappings with identifier and reason
Only include candidate identifiers actually returned by the tool or otherwise
verifiable from the supplied project/catalog context. Do not claim electrical
equivalence without supporting facts; flag compatibility as requiring datasheet review.
"""

def configure_auth(password, username=None):
    """Set server credentials in memory; they are never written to the diagnostic log."""
    global SERVER_PASSWORD, SERVER_USERNAME
    SERVER_PASSWORD = password or ""
    if username:
        SERVER_USERNAME = username

def client(timeout=1800):
    """Create an authenticated client for the OpenCode v2 HTTP API."""
    auth = (SERVER_USERNAME, SERVER_PASSWORD) if SERVER_PASSWORD else None
    return httpx.Client(base_url=f"{URL.rstrip('/')}/api/", timeout=timeout, auth=auth)

def _request_json(c, method, path, *, project=None, body=None, params=None):
    query = dict(params or {})
    if project and path in {"mcp", "provider"}:
        query["location[directory]"] = str(Path(project).resolve())
    LOGGER.info("OpenCode API request started: method=%s endpoint=%s", method, path)
    response = c.request(method, path, json=body, params=query or None)
    LOGGER.info("OpenCode API response received: endpoint=%s status=%s",
                path, response.status_code)
    response.raise_for_status()
    if response.status_code == 204:
        return None
    try:
        data = response.json()
    except ValueError as e:
        raise RuntimeError(f"OpenCode API returned non-JSON data for {path}.") from e
    if not isinstance(data, dict):
        raise RuntimeError(f"OpenCode API returned an unexpected response for /api/{path}.")
    return data

def check(project=None):
    """Is the AI server up, which providers does it offer, and are the MCP tools connected?"""
    directory = str(Path(project).resolve()) if project else None
    config_exists = bool(project and (Path(project) / "opencode.json").is_file())
    LOGGER.info("OpenCode check started: url=%s directory=%s project_opencode_json=%s",
                _safe_url(URL), directory or "<not selected>", config_exists)
    try:
        with client(timeout=20) as c:
            health = _request_json(c, "GET", "info")
    except Exception as e:
        LOGGER.exception("OpenCode health check failed: url=%s directory=%s",
                         _safe_url(URL), directory)
        status = getattr(getattr(e, "response", None), "status_code", None)
        stage = "server authentication" if status == 401 else "server health"
        message = ("OpenCode requires the server password. Enter the password printed by "
                   "`opencode serve` in the app." if status == 401 else f"{type(e).__name__}: {e}")
        return {"available": False, "stage": stage, "error": message}

    if not isinstance(health, dict) or not health.get("version"):
        LOGGER.error("OpenCode info endpoint returned an unexpected JSON shape.")
        return {"available": False, "stage": "server health",
                "error": "OpenCode returned invalid server info from its /api/info endpoint."}
    details = {"available": True, "version": health["version"],
               "directory": directory, "project_opencode_json": config_exists}
    for endpoint, key in (("provider", "providers"), ("mcp", "mcp")):
        try:
            with client(timeout=20) as c:
                response = _request_json(c, "GET", endpoint, project=project)
            items = response.get("data")
            if not isinstance(items, list):
                raise RuntimeError(f"OpenCode returned an invalid {endpoint} response.")
            if endpoint == "provider":
                details[key] = [item["id"] for item in items if isinstance(item, dict) and "id" in item]
            else:
                details[key] = {}
                for item in items:
                    if not isinstance(item, dict) or "name" not in item:
                        continue
                    status = item.get("status")
                    if isinstance(status, dict):
                        status = status.get("status", "unknown")
                        if status in {"failed", "needs_auth"} and item.get("error"):
                            status = f"{status}: {item['error']}"
                    details[key][item["name"]] = status
        except Exception as e:
            LOGGER.exception("OpenCode %s check failed: directory=%s", endpoint, directory)
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status == 401:
                details[f"{key[:-1] if key.endswith('s') else key}_error"] = (
                    "Authentication failed. Enter the server password printed by `opencode serve`.")
            else:
                details[f"{key[:-1] if key.endswith('s') else key}_error"] = f"{type(e).__name__}: {e}"
    LOGGER.info("OpenCode check completed: version=%s providers=%s mcp=%s",
                details.get("version"), details.get("providers", details.get("provider_error")),
                details.get("mcp", details.get("mcp_error")))
    return details

def parse(answer):
    fence = re.search(r"```(?:yaml|yml)?\s*\n(.*?)```", answer, re.S)
    try:
        data = yaml.safe_load(fence.group(1) if fence else answer)
        if isinstance(data, dict) and "status" in data:
            return data
    except yaml.YAMLError:
        pass
    return {"status": "unparsed", "raw": answer[-2000:]}

def _run_prompt(project, prompt, agent, session_id=None):
    directory = str(Path(project).resolve())
    model = os.environ.get("OPENCODE_MODEL")
    session_body = {"agent": agent, "location": {"directory": directory}}
    if model:
        provider, model_id = model.split("/", 1)
        session_body["model"] = {"providerID": provider, "id": model_id}
    LOGGER.info("OpenCode prompt started: directory=%s agent=%s session=%s",
                directory, agent, session_id or "<new>")
    ACTIVITY.update(session=session_id, stage="connecting", started=time.time(), ended=0, error="", prompt=prompt)
    try:
        with client() as c:
            if session_id is None:
                LOGGER.info("OpenCode session creation started: directory=%s", directory)
                created = _request_json(c, "POST", "session", body=session_body)
                session_id = created.get("data", {}).get("id")
                if not session_id:
                    raise RuntimeError("OpenCode did not return a session ID.")
                LOGGER.info("OpenCode session created: session=%s", session_id)
            else:
                LOGGER.info("Reusing OpenCode session: session=%s", session_id)
            ACTIVITY.update(session=session_id, stage="sending")
            LOGGER.info("OpenCode prompt submission started: session=%s", session_id)
            _request_json(c, "POST", f"session/{session_id}/prompt", body={"text": prompt})
            LOGGER.info("OpenCode prompt submitted: session=%s", session_id)
            ACTIVITY.update(stage="thinking")
            LOGGER.info("Waiting for OpenCode session: session=%s", session_id)
            _request_json(c, "POST", f"experimental/session/{session_id}/wait")
            LOGGER.info("OpenCode session completed: session=%s", session_id)
            messages = _request_json(
                c, "GET", f"session/{session_id}/message",
                params={"type": "assistant", "order": "desc", "limit": "10"})
            items = messages.get("data", [])
            message_id = next((item.get("id") for item in items
                               if isinstance(item, dict) and item.get("type") == "assistant"), None)
            if not message_id:
                raise RuntimeError("OpenCode completed the session without an assistant message.")
            message = _request_json(c, "GET", f"session/{session_id}/message/{message_id}")
    except Exception as failure:
        ACTIVITY.update(stage="failed", ended=time.time(), error=str(failure))
        LOGGER.exception("OpenCode prompt failed: directory=%s session=%s", directory, session_id)
        raise
    data = message.get("data", {})
    error = data.get("error")
    if error:
        LOGGER.error("OpenCode returned an assistant error: directory=%s session=%s",
                     directory, session_id)
        ACTIVITY.update(stage="failed", ended=time.time(), error=str(error))
        raise RuntimeError(str(error))
    answer = "\n".join(part.get("text", "") for part in data.get("content", [])
                       if isinstance(part, dict) and part.get("type") == "text")
    if not answer.strip():
        LOGGER.error("OpenCode returned no assistant text: directory=%s session=%s", directory, session_id)
        raise RuntimeError("OpenCode returned no text in its assistant response.")
    LOGGER.info("OpenCode prompt completed: directory=%s session=%s response_chars=%s",
                directory, session_id, len(answer))
    ACTIVITY.update(stage="done", ended=time.time())
    return session_id, answer

def chat(project, prompt, session_id=None):
    """Send a read-only chat message in the selected project's OpenCode session."""
    reviewed, communication_id = _review_task({"message": prompt}, "Project question")
    try:
        text = ("Answer the user's question directly. This chat is read-only; do not modify "
                "project files. Use available MCP tools to inspect the selected project when useful.\n\n"
                f"{reviewed['message']}")
        next_session, answer = _run_prompt(project, text, "plan", session_id)
    except Exception as error:
        _finish_communication(communication_id, error=f"{type(error).__name__}: {error}")
        raise
    _finish_communication(communication_id, response=answer)
    return next_session, answer

def parse_yaml_mapping(answer):
    """Parse a model response that must be one YAML mapping."""
    fence = re.search(r"```(?:yaml|yml)?\s*\n(.*?)```", answer, re.S | re.I)
    try:
        data = yaml.safe_load(fence.group(1) if fence else answer)
    except yaml.YAMLError as e:
        raise RuntimeError("The AI did not return valid YAML. Ask it to retry with the required format.") from e
    if not isinstance(data, dict):
        raise RuntimeError("The AI response must be a YAML mapping.")
    return data

def structured(project, task, format_prompt, agent="plan", session_id=None, operation="Structured AI request"):
    """Send a bounded YAML task and require a YAML mapping in the response."""
    reviewed, communication_id = _review_task(task, operation)
    try:
        text = yaml.safe_dump(reviewed, sort_keys=False, allow_unicode=True)
        prompt = (f"{format_prompt.strip()}\n\nTASK (YAML):\n{text}\n"
                  "\nFollow the requested schema exactly. Do not add prose outside YAML.")
        next_session_id, answer = _run_prompt(project, prompt, agent, session_id)
        result = parse_yaml_mapping(answer)
    except Exception as error:
        _finish_communication(communication_id, error=f"{type(error).__name__}: {error}")
        raise
    _finish_communication(communication_id, response=answer)
    return next_session_id, result

def classify_message(project, message, session_id=None):
    """Classify one user request into a small, explicit web-app workflow."""
    task = {"user_request": message,
            "project_context": "Use project MCP tools only if answering requires inspection. "
                               "Do not modify project files."}
    next_session_id, intent = structured(
        project, task, INTENT_PROMPT, "plan", session_id, "Classify operator request")
    allowed = {"answer", "search_parts", "alternatives", "design_request"}
    action = intent.get("action")
    if action not in allowed:
        raise RuntimeError("The AI returned an unsupported request action.")
    if action == "answer" and not isinstance(intent.get("response"), str):
        raise RuntimeError("The AI response was missing its answer text.")
    if action in {"search_parts", "alternatives"}:
        if not isinstance(intent.get("query"), str) or not intent["query"].strip():
            raise RuntimeError("The AI response was missing its part search query.")
        if not isinstance(intent.get("package", ""), str):
            raise RuntimeError("The AI returned an invalid package filter.")
    if action == "design_request":
        if intent.get("mode") not in {"design", "upgrade"}:
            raise RuntimeError("The AI returned an invalid design mode.")
        if not isinstance(intent.get("feature_request"), str) or not intent["feature_request"].strip():
            raise RuntimeError("The AI response was missing its design request.")
    return next_session_id, intent

def review_parts(project, request, parts, session_id=None):
    """Ask the AI to compare only the catalog facts returned by the supplier."""
    task = {"user_request": request, "catalog_candidates": parts}
    return structured(project, task, PART_REVIEW_PROMPT, "plan", session_id, "Compare catalog candidates")

def suggest_alternatives(project, identifier, session_id=None):
    """Request alternatives through Copper and return their source identifiers."""
    task = {"reference_part": identifier}
    return structured(project, task, ALTERNATIVES_PROMPT, "plan", session_id, "Find part alternatives")

def ask(project, task, agent):
    """Send the task as YAML and return the AI's YAML reply as a dict."""
    operation = f"KiCad {task.get('action', 'design')} workflow"
    reviewed, communication_id = _review_task(task, operation)
    try:
        folder = Path(project) / ".design_agent"
        text = yaml.safe_dump(reviewed, sort_keys=False, allow_unicode=True)
        (folder / "task.yaml").write_text(text, "utf-8")
        session_id, answer = _run_prompt(project, text + REPLY_FORMAT, agent)
    except Exception as error:
        _finish_communication(communication_id, error=f"{type(error).__name__}: {error}")
        raise
    _finish_communication(communication_id, response=answer)
    reply = parse(answer)
    reply["session_id"] = session_id
    (folder / "reply.yaml").write_text(yaml.safe_dump(reply, sort_keys=False, allow_unicode=True), "utf-8")
    return reply

def activity():
    """What the AI is doing now: stage, thinking, tool calls, reply and token count."""
    now = {**ACTIVITY, "parts": [], "tokens": 0}
    now["elapsed"] = int((now["ended"] or time.time()) - now["started"]) if now["started"] else 0
    if not now["session"]:
        return now
    try:
        with client(timeout=5) as c:
            items = _request_json(c, "GET", f"session/{now['session']}/message",
                                  params={"type": "assistant", "order": "desc", "limit": "8"}).get("data", [])
        for message in reversed(items):
            used = message.get("tokens") or {}
            now["tokens"] += sum(used.get(key, 0) for key in ("input", "output", "reasoning"))
            for part in message.get("content") or []:
                if part.get("type") in ("reasoning", "text"):
                    now["parts"].append({"type": part["type"], "text": part.get("text", "")})
                elif part.get("type") == "tool":
                    now["parts"].append({"type": "tool", "name": part.get("name", ""),
                                         "status": (part.get("state") or {}).get("status", "")})
    except Exception as error:
        now["poll_error"] = f"Could not read AI progress: {type(error).__name__}: {error}"
    return now