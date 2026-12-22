"""The only module that talks to the AI. App -> AI: task.yaml. AI -> app: reply.yaml."""
import os, re
from pathlib import Path
import yaml
from opencode_ai import Opencode

URL = os.environ.get("OPENCODE_URL", "http://127.0.0.1:4096")
REPLY_FORMAT = """
# Reply with YAML only, no prose, quoting every string, with exactly these keys:
# status: ok or blocked
# summary: at most 3 lines
# plan: []
# files_changed: []
# open_questions: []
# next_gate: ""
"""

def client(project=None, timeout=1800):
    # "directory" makes the server work in the selected project, with that project's MCP config
    query = {"directory": str(Path(project).resolve())} if project else None
    return Opencode(base_url=URL, timeout=timeout, max_retries=0, default_query=query)

def check(project=None):
    """Is the AI server up, which providers does it offer, and are the MCP tools connected?"""
    try:
        c = client(project, timeout=20)
        return {"available": True,
                "version": c.get("/global/health", cast_to=object)["version"],
                "sessions": len(c.session.list()),
                "providers": [p.id for p in c.app.providers().providers],
                "mcp": {name: info.get("status") for name, info in c.get("/mcp", cast_to=object).items()}}
    except Exception as e:
        return {"available": False, "error": f"{type(e).__name__}: {e}"}

def parse(answer):
    fence = re.search(r"```(?:yaml|yml)?\s*\n(.*?)```", answer, re.S)
    try:
        data = yaml.safe_load(fence.group(1) if fence else answer)
        if isinstance(data, dict) and "status" in data:
            return data
    except yaml.YAMLError:
        pass
    return {"status": "unparsed", "raw": answer[-2000:]}

def ask(project, task, agent):
    """Send the task as YAML and return the AI's YAML reply as a dict."""
    folder = Path(project) / ".design_agent"
    text = yaml.safe_dump(task, sort_keys=False, allow_unicode=True)
    (folder / "task.yaml").write_text(text, "utf-8")
    body = {"agent": agent, "parts": [{"type": "text", "text": text + REPLY_FORMAT}]}
    if os.environ.get("OPENCODE_MODEL"):  # provider/model
        provider, model = os.environ["OPENCODE_MODEL"].split("/", 1)
        body["model"] = {"providerID": provider, "modelID": model}
    c = client(project)
    session = c.session.create()
    result = c.post(f"/session/{session.id}/message", cast_to=object, body=body)
    if result["info"].get("error"):
        reply = {"status": "failed", "error": result["info"]["error"]}
    else:
        reply = parse("\n".join(p.get("text", "") for p in result["parts"] if p["type"] == "text"))
    reply["session_id"] = session.id
    (folder / "reply.yaml").write_text(yaml.safe_dump(reply, sort_keys=False, allow_unicode=True), "utf-8")
    return reply