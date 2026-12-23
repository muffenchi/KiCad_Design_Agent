"""State, gates, safety checks, OpenCode adapter and supplier search (no UI code)."""
import hashlib, json, os, re, shutil, subprocess, time, urllib.parse, urllib.request
from pathlib import Path
import yaml
import ai

SUFFIXES = {".kicad_sch", ".kicad_pcb", ".kicad_pro", ".kicad_sym", ".kicad_mod", ".kicad_dru"}
TABLES = {"sym-lib-table", "fp-lib-table"}

def find_kicad_cli():
    """Resolve the KiCad CLI from configuration, PATH, or standard Windows installs."""
    configured = os.environ.get("KICAD_CLI")
    if configured:
        path = Path(configured).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"KICAD_CLI is set, but the executable does not exist: {path}")
        return str(path.resolve())

    executable = shutil.which("kicad-cli")
    if executable:
        return executable

    if os.name == "nt":
        roots = {
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "KiCad",
            Path(os.environ.get("ProgramW6432", r"C:\Program Files")) / "KiCad",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "KiCad",
        }
        candidates = [path for root in roots if root.is_dir()
                     for path in root.glob("*/bin/kicad-cli.exe") if path.is_file()]
        if candidates:
            def version_key(path):
                match = re.search(r"\d+(?:\.\d+)*", path.parent.parent.name)
                return tuple(int(part) for part in match.group().split(".")) if match else ()

            return str(max(candidates, key=version_key))
    return None

def state(root):
    d = Path(root) / ".design_agent"
    d.mkdir(exist_ok=True)
    return d

def load(path, default):
    path = Path(path)
    return yaml.safe_load(path.read_text("utf-8")) if path.exists() else default  # YAML also reads JSON

def save(path, data):
    path = Path(path)
    text = yaml.safe_dump(data, sort_keys=False) if path.suffix == ".yaml" else json.dumps(data, indent=2)
    path.write_text(text, "utf-8")

# ---------- gates: an approval is bound to the exact content approved ----------
def digest(*objs):
    return hashlib.sha256(json.dumps(objs, sort_keys=True).encode()).hexdigest()

def approve(root, gate, *objs):
    path = state(root) / "approvals.json"
    save(path, {**load(path, {}), gate: digest(*objs)})

def approved(root, gate, *objs):
    return load(state(root) / "approvals.json", {}).get(gate) == digest(*objs)

# ---------- project files, snapshot, restore ----------
def design_files(root):
    for p in Path(root).rglob("*"):
        parts = p.relative_to(root).parts
        if p.is_file() and (p.suffix in SUFFIXES or p.name in TABLES) and not p.name.startswith("_autosave") \
                and not any(x == ".design_agent" or x.endswith("-backups") for x in parts):
            yield p

def hashes(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in design_files(root)}

def snapshot(root):
    dest = state(root) / "snapshots" / f"{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns() % 10**6}"
    dest.mkdir(parents=True)
    for p in design_files(root):
        target = dest / p.relative_to(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, target)
    return dest

def restore(root, snap):
    saved = {p.relative_to(snap) for p in Path(snap).rglob("*") if p.is_file()}
    for p in list(design_files(root)):
        if p.relative_to(root) not in saved:
            p.unlink()
    for rel in saved:
        (Path(root) / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(Path(snap) / rel, Path(root) / rel)

def lcsc_ids(root):
    pattern = re.compile(r'\(property\s+"[^"]*(?:LCSC|JLC)[^"]*"\s+"(C\d+)"')
    return {m for p in Path(root).rglob("*.kicad_sch") if ".design_agent" not in p.parts
            for m in pattern.findall(p.read_text("utf-8", errors="ignore"))}

# ---------- verification is run by the app, never taken from the agent ----------
def count_severities(node, out):
    if isinstance(node, dict):
        if "severity" in node and "type" in node:
            out[node["severity"]] = out.get(node["severity"], 0) + 1
        node = list(node.values())
    if isinstance(node, list):
        for child in node:
            count_severities(child, out)
    return out

def verify(root):
    try:
        cli = find_kicad_cli()
    except FileNotFoundError as error:
        return {"error": str(error)}
    pros = sorted(Path(root).glob("*.kicad_pro"))
    if not pros:
        return {"error": f"No .kicad_pro file was found in the project folder: {Path(root).resolve()}"}
    if not cli:
        return {"error": "kicad-cli was not found. Install KiCad or set KICAD_CLI to its full executable path."}
    result = {}
    for name, kind, ext, extra in (("erc", "sch", ".kicad_sch", []),
                                   ("drc", "pcb", ".kicad_pcb", ["--schematic-parity"])):
        source, out = pros[0].with_suffix(ext), state(root) / f"{name}.json"
        if not source.exists():
            result[name] = "not run: no file"
            continue
        out.unlink(missing_ok=True)
        r = subprocess.run([cli, kind, name, "--format", "json", "--severity-all", *extra,
                            "-o", str(out), str(source)], capture_output=True, text=True)
        result[name] = count_severities(load(out, {}), {}) if out.exists() else f"failed: {r.stderr[-300:]}"
    return result

# ---------- one gated run ----------
def execute(root, action, mode, spec, bom):
    """action: 'plan' (read-only) or 'apply' (writes). Gates are checked here, not in the UI."""
    write = action == "apply"
    if (write or mode != "review") and not approved(root, "spec", spec):
        raise RuntimeError("Spec gate: lock the current spec first.")
    if write:
        if mode == "review":
            raise RuntimeError("Review mode is read-only.")
        if not approved(root, "bom", spec, bom):
            raise RuntimeError("Parts gate: approve the current BOM first.")
        if not list(Path(root).glob("*.kicad_pro")):
            raise RuntimeError("Create an empty KiCad project in this folder first.")
    elif not approved(root, "bom", spec, bom):
        bom = []  # only approved parts ever reach the agent
    task = {"mode": mode, "action": action, "project": str(Path(root).resolve()),
            "spec": {k: v for k, v in spec.items() if v},
            "bom": [{k: p[k] for k in (
                "role", "supplier", "sku", "lcsc", "mpn", "package", "note", "references"
            ) if p.get(k)} for p in bom],
            "rules": ["You may edit files inside the project." if write else "Read only: do not modify any file.",
                      "Use only parts in bom. Never substitute; list missing parts in open_questions.",
                      "Record each part's manufacturer, MPN, and supplier SKU when available; set LCSC only when the approved BOM has an LCSC number.",
                      "For bom entries with references, substitute only those schematic references and preserve their existing connectivity.",
                      "Use the Copper KiCad tools for schematic and PCB work.",
                      "In upgrade mode change only what spec.features requires.",
                      "Do not report ERC or DRC; the app runs them."]}
    snap, before, ids_before = snapshot(root), hashes(root), lcsc_ids(root)
    if write:
        save(state(root) / "undo.json", str(snap))
    try:
        report = ai.ask(root, task, "build" if write else "plan")
    finally:
        after = hashes(root)
        changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
    report["actual_changes"] = changed
    if changed and not write:
        report["violation"] = f"Files changed during a read-only run (the agent, or a save in KiCad). Nothing was overwritten; earlier copies are in {snap}"
    if write:
        ids, wanted = lcsc_ids(root), {p["lcsc"] for p in bom if p.get("lcsc")}
        report["bom_check"] = {"unapproved_new": sorted(ids - ids_before - wanted),
                               "approved_but_missing": sorted(wanted - ids)}
        report["verify"] = verify(root)
    report["snapshot"] = str(snap)
    save(state(root) / "last_report.json", report)
    with open(state(root) / "task_history.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"t": time.ctime(), "action": action, "mode": mode,
                            "status": report.get("status"), "changed": changed}) + "\n")
    return report

def chat(root, prompt, session_id=None):
    """Run a chat turn and restore any KiCad design files changed by the agent."""
    return _read_only(root, lambda: ai.chat(root, prompt, session_id))

def classify_message(root, prompt, session_id=None):
    """Classify a user request without allowing the AI to change project files."""
    return _read_only(root, lambda: ai.classify_message(root, prompt, session_id))

def review_parts(root, request, parts, session_id=None):
    """Review supplier candidates in a read-only AI session."""
    return _read_only(root, lambda: ai.review_parts(root, request, parts, session_id))

def suggest_alternatives(root, identifier, session_id=None):
    """Request alternative part identifiers without allowing design-file changes."""
    return _read_only(root, lambda: ai.suggest_alternatives(root, identifier, session_id))

def _read_only(root, operation):
    snap, before = snapshot(root), hashes(root)
    try:
        result = operation()
    finally:
        after = hashes(root)
        changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
        if changed:
            raise RuntimeError(f"KiCad files changed during a read-only request. Nothing was overwritten; earlier copies are in {snap}")
    return result

def create_project(root, name):
    """Ask Copper to initialize a new project in an empty, user-selected directory."""
    root = Path(root).expanduser().resolve()
    if not name or not name.strip():
        raise ValueError("Enter a project name.")
    if any(char in name for char in '<>:"/\\|?*') or name.strip() in {"", ".", ".."}:
        raise ValueError("Project name contains a character that is invalid in a KiCad project filename.")
    if root.exists():
        if not root.is_dir() or any(p.name != ".design_agent" for p in root.iterdir()):
            raise ValueError("Choose a new or empty project folder.")
    else:
        if not root.parent.is_dir():
            raise ValueError("The parent folder must already exist.")
        root.mkdir()
    state(root)
    snap = snapshot(root)
    task = {
        "mode": "design",
        "action": "create_project",
        "project": str(root),
        "project_name": name.strip(),
        "spec": {},
        "bom": [],
        "rules": [
            "Create a new KiCad project only inside the selected project directory.",
            "Use Copper KiCad tools, including project_create when available.",
            "Do not modify files outside the selected project directory.",
            "Do not place components or invent requirements; initialize an empty project.",
            "Return status: ok only after the project files have been created.",
        ],
    }
    try:
        report = ai.ask(root, task, "build")
        if report.get("status") != "ok" or not list(root.glob("*.kicad_pro")):
            summary = str(report.get("summary", "")).strip()
            status = str(report.get("status", "unknown"))
            detail = f" Copper reply status: {status}."
            if summary:
                detail += f" {summary}"
            raise RuntimeError("Copper did not create a KiCad project." + detail)
    except Exception:
        restore(root, snap)
        for generated in root.rglob("*"):
            if ".design_agent" not in generated.parts and (generated.is_file() or generated.is_symlink()):
                generated.unlink()
        raise
    report["snapshot"] = str(snap)
    save(state(root) / "last_report.json", report)
    return report

# ---------- suppliers: add a function here for DigiKey/Mouser ----------
def search_lcsc(query, package=""):
    params = {"q": query, "limit": 25, "full": "true", **({"package": package} if package else {})}
    req = urllib.request.Request("https://jlcsearch.tscircuit.com/api/search?" + urllib.parse.urlencode(params),
                                 headers={"User-Agent": "design-agent/0.1"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        items = json.load(resp).get("components", [])
    out = []
    for c in items:
        price = c.get("price")
        if isinstance(price, str) and price.startswith("["):
            price = json.loads(price)
        if isinstance(price, list):
            price = price[0].get("price") if price else None
        lcsc = str(c.get("lcsc", "")).upper()
        out.append({"lcsc": lcsc if lcsc.startswith("C") else f"C{lcsc}",
                    "mpn": c.get("mfr", ""), "package": c.get("package", ""),
                    "stock": c.get("stock", 0), "price": price,
                    "basic": bool(c.get("is_basic") or c.get("basic"))})
    return sorted(out, key=lambda p: (not p["basic"], -(p["stock"] or 0)))

def lookup_lcsc(identifier):
    """Resolve one LCSC number or manufacturer part number to an exact catalog result."""
    identifier = str(identifier).strip()
    if not identifier:
        raise ValueError("Enter an LCSC number or manufacturer part number.")
    candidates = search_lcsc(identifier)
    wanted = identifier.upper()
    if wanted.isdigit():
        wanted = f"C{wanted}"
    for part in candidates:
        if part["lcsc"].upper() == wanted or part["mpn"].strip().upper() == wanted:
            return part
    raise LookupError(f"No exact LCSC catalog result found for {identifier}.")