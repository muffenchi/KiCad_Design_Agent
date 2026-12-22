"""KiCad design cockpit: run with  python app.py"""
from pathlib import Path
import PySimpleGUI as sg
import yaml
import ai
import core

FIELDS = [("name", "Project name", ""), ("board_mm", "Board size W x H (mm)", "50 x 40"),
          ("mounting", "Mounting / enclosure", "4 x M3"), ("rails", "Voltage rails", "5V, 3V3"),
          ("max_current_a", "Max current (A)", "1"), ("interfaces", "Interfaces", "USB, I2C"),
          ("layers", "Layers", "2"), ("min_trace_space_mm", "Min trace / space (mm)", "0.15 / 0.15"),
          ("via_mm", "Via drill / diameter (mm)", "0.3 / 0.6"), ("fab", "Fab / assembly", "JLCPCB PCBA"),
          ("quantity", "Quantity", "5"), ("budget_usd", "Budget per board (USD)", "")]
BUSY_KEYS = ["Open", "Search", "Propose plan / review", "Apply", "Run ERC/DRC", "Undo last apply", "Check AI"]

def table(key, headings, widths, rows=8):
    return sg.Table([], headings, key=key, col_widths=widths, auto_size_columns=False, num_rows=rows,
                    justification="left", select_mode=sg.TABLE_SELECT_MODE_BROWSE, expand_x=True)

sg.theme("SystemDefaultForReal")
spec_tab = [[sg.Text(label, size=24), sg.Input(default, key=f"-S-{k}-", enable_events=True)]
            for k, label, default in FIELDS]
spec_tab += [[sg.Text("Features / changes\n(one per line)", size=24),
              sg.Multiline(key="-S-features-", size=(45, 5), enable_events=True)],
             [sg.Button("Lock spec")]]
parts_tab = [[sg.Text("Role"), sg.Input(key="-ROLE-", size=12), sg.Text("Search"), sg.Input(key="-Q-", size=28),
              sg.Text("Package"), sg.Input(key="-PKG-", size=10), sg.Button("Search")],
             [table("-RESULTS-", ["LCSC", "MPN", "Package", "Stock", "USD", "Basic"], [10, 28, 16, 10, 8, 6])],
             [sg.Text("Constraint note"), sg.Input(key="-NOTE-", size=40), sg.Button("Use for role")],
             [table("-BOM-", ["Role", "LCSC", "MPN", "Package", "Note"], [14, 10, 28, 16, 24], 6)],
             [sg.Button("Remove part"), sg.Button("Approve BOM")]]
run_tab = [[sg.Button("Propose plan / review"), sg.Button("Apply"), sg.Button("Run ERC/DRC"),
            sg.Button("Undo last apply")],
           [sg.Multiline(key="-REPORT-", size=(90, 22), disabled=True, font=("Courier", 10),
                         expand_x=True, expand_y=True)]]
layout = [[sg.Text("KiCad project folder"), sg.Input(key="-DIR-", expand_x=True), sg.FolderBrowse(),
           sg.Button("Open"), sg.Text("Mode"),
           sg.Combo(["review", "design", "upgrade"], "review", key="-MODE-", readonly=True, enable_events=True)],
          [sg.Button("Check AI"), sg.Text("AI: checking...", key="-AI-", expand_x=True)],
          [sg.Text("Open a project folder to begin.", key="-GATES-", expand_x=True)],
          [sg.TabGroup([[sg.Tab("Spec", spec_tab), sg.Tab("Parts", parts_tab), sg.Tab("Execute", run_tab)]],
                       expand_x=True, expand_y=True)]]
window = sg.Window("KiCad Design Agent", layout, resizable=True, finalize=True,
                   enable_close_attempted_event=True)

project, bom, results, busy = None, [], [], False

def get_spec(v):
    spec = {k: v[f"-S-{k}-"].strip() for k, _, _ in FIELDS}
    spec["features"] = [x.strip() for x in v["-S-features-"].splitlines() if x.strip()]
    return spec

def check(spec):
    for key in ("name", "board_mm", "rails", "layers"):
        if not spec[key]:
            raise ValueError(f"Fill in: {key}")
    if not spec["layers"].isdigit():
        raise ValueError("Layers must be a whole number.")
    float(spec["max_current_a"] or 0)

def show(data):
    window["-REPORT-"].update(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))

def show_bom():
    window["-BOM-"].update([[p.get(k, "") for k in ("role", "lcsc", "mpn", "package", "note")] for p in bom])

def refresh(v):
    ready = False
    if project:
        spec, mode = get_spec(v), v["-MODE-"]
        s, b = core.approved(project, "spec", spec), core.approved(project, "bom", spec, bom)
        ready = s and b and mode != "review"
        window["-GATES-"].update(f"1. Spec {'locked' if s else 'NOT locked'}     "
                                 f"2. Parts {'approved' if b else 'NOT approved'}     "
                                 f"3. Apply {'ready' if ready else 'blocked'}" + ("     Working..." if busy else ""))
    for key in BUSY_KEYS:
        window[key].update(disabled=busy or (key == "Apply" and not ready))

def background(kind, fn, *args):
    global busy
    busy = True
    def work():
        try:
            return kind, True, fn(*args)
        except Exception as e:
            return kind, False, str(e)
    window.perform_long_operation(work, "-DONE-")

def open_project(folder):
    global project, bom
    if not folder or not Path(folder).is_dir():
        raise ValueError("Choose an existing folder.")
    project = folder
    saved = core.load(core.state(project) / "design_spec.yaml", {})
    for k, _, default in FIELDS:
        window[f"-S-{k}-"].update(saved.get(k, default))
    window["-S-features-"].update("\n".join(saved.get("features", [])))
    bom = core.load(core.state(project) / "approved_bom.json", [])
    show_bom()
    show({"files": sorted(core.hashes(project)),
          "last_report": core.load(core.state(project) / "last_report.json", None)})

def ai_text(s):
    if not s["available"]:
        return f"AI not available. Run: opencode serve --port 4096  ({s['error'][:70]})"
    mcp = ", ".join(f"{k} {v}" for k, v in s["mcp"].items()) or "none (Copper missing)"
    return f"AI ready: OpenCode {s['version']}, MCP: {mcp}"

background("ai", ai.check, None)
for key in BUSY_KEYS:
    window[key].update(disabled=True)
while True:
    event, v = window.read()
    if event in (sg.WIN_CLOSED, sg.WIN_CLOSE_ATTEMPTED_EVENT):
        if busy and event != sg.WIN_CLOSED:  # closing now would skip the read-only guard
            sg.popup("A task is still running. Wait for it to finish.")
            continue
        break
    try:
        if event == "Open":
            open_project(v["-DIR-"])
            v = window.read(timeout=0)[1]
            background("ai", ai.check, project)
        elif event == "-DONE-":
            busy = False
            kind, ok, data = v["-DONE-"]
            if not ok:
                sg.popup_error(data)
            elif kind == "search":
                results = data
                window["-RESULTS-"].update([[p[k] for k in ("lcsc", "mpn", "package", "stock", "price", "basic")]
                                            for p in results])
            elif kind == "ai":
                window["-AI-"].update(ai_text(data))
            else:
                show(data)
        elif event == "Check AI":
            background("ai", ai.check, project)
        elif event == "Search":
            if not v["-Q-"].strip():
                raise ValueError("Type a part number or keywords.")
            background("search", core.search_lcsc, v["-Q-"].strip(), v["-PKG-"].strip())
        elif event in ("Lock spec", "Use for role", "Remove part", "Approve BOM") + tuple(BUSY_KEYS):
            if not project:
                raise ValueError("Open a project folder first.")
            spec, mode = get_spec(v), v["-MODE-"]
            if event == "Lock spec":
                check(spec)
                core.save(core.state(project) / "design_spec.yaml", spec)
                core.approve(project, "spec", spec)
            elif event == "Use for role":
                role = v["-ROLE-"].strip()
                if not role or not v["-RESULTS-"]:
                    raise ValueError("Enter a role and select a search result.")
                part = {"role": role, **results[v["-RESULTS-"][0]], "note": v["-NOTE-"].strip()}
                bom = [p for p in bom if p["role"] != role] + [part]
                show_bom()
            elif event == "Remove part" and v["-BOM-"]:
                del bom[v["-BOM-"][0]]
                show_bom()
            elif event == "Approve BOM":
                if not bom or not core.approved(project, "spec", spec):
                    raise ValueError("Lock the spec and add at least one part first.")
                core.save(core.state(project) / "approved_bom.json", bom)
                core.approve(project, "bom", spec, bom)
            elif event == "Propose plan / review":
                background("run", core.execute, project, "plan", mode, spec, list(bom))
            elif event == "Apply":
                warning = "KiCad lock files found: close KiCad or it may overwrite changes.\n\n" \
                    if list(Path(project).rglob("*.lck")) else ""
                if sg.popup_yes_no(warning + "Let the agent edit this project? A snapshot is taken first.") == "Yes":
                    background("run", core.execute, project, "apply", mode, spec, list(bom))
            elif event == "Run ERC/DRC":
                background("run", core.verify, project)
            elif event == "Undo last apply":
                snap = core.load(core.state(project) / "undo.json", None)
                if not snap:
                    raise ValueError("Nothing to undo yet.")
                if sg.popup_yes_no("Restore the files from before the last Apply?") == "Yes":
                    core.restore(project, snap)
                    show({"restored_from": snap})
    except Exception as e:
        sg.popup_error(str(e))
    refresh(v)

window.close()