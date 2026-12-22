# KiCad Design Agent

A parameter-first desktop app for AI-assisted PCB design in KiCad. You enter technical parameters and approve parts, and the AI receives them as short, fixed YAML requests instead of a chat.

**Status: first version.** The main SDK calls were tested against OpenCode 1.19.6 with a stand-in model. The finished app has not yet been run on a real KiCad project or with Copper.

## 1. Goal

Build a design facilitator, not a chatbot:

- Less typing and fewer wasted tokens
- Decisions that are structured and can be traced later
- The engineer stays in control of every change

## 2. Core idea: gates and payloads

| Gate | You | The app |
|---|---|---|
| 1. Spec | Enter constraints, click **Lock spec** | Saves `design_spec.yaml` |
| 2. Parts | Search LCSC, pick a part per role, click **Approve BOM** | Saves `approved_bom.json` |
| 3. Execute | **Propose plan / review**, then **Apply** | Takes a snapshot, sends `task.yaml` |
| 4. Verify | Read the report, inspect in KiCad | After Apply, runs ERC/DRC and checks part numbers |

An approval is tied to the exact content you approved. If you edit the spec, lock it and approve the BOM again.

## 3. Architecture

```
┌──────────────────────────────────┐
│ app.py   PySimpleGUI             │  Spec, Parts, Execute tabs
└────────────────┬─────────────────┘
┌────────────────▼─────────────────┐
│ core.py  gates, snapshots,       │──▶ LCSC search (jlcsearch)
│          ERC/DRC, reports        │──▶ kicad-cli
└────────────────┬─────────────────┘
                 │  task.yaml ▼   ▲ reply.yaml
┌────────────────▼─────────────────┐
│ ai.py    opencode_ai SDK         │
└────────────────┬─────────────────┘
                 │  HTTP, 127.0.0.1:4096
┌────────────────▼─────────────────┐
│ opencode serve + Copper MCP      │──▶ KiCad project files
└──────────────────────────────────┘
```

KiCad remains the CAD tool. This app is the control panel.

## 4. What the app and the AI exchange

Request (`task.yaml`, the part numbers here are made-up examples):

```yaml
mode: upgrade
action: apply
project: /home/me/boards/avax
spec:
  name: avax
  rails: 5V, 3V3
  layers: '4'
  features:
  - add battery charger
bom:
- role: charger
  lcsc: C00000
  mpn: EXAMPLE-CHARGER
  package: SOT-23-5
rules:
- You may edit files inside the project.
- Use only parts in bom. Never substitute; list missing parts in open_questions.
```

Answer (`reply.yaml`):

```yaml
status: ok            # or blocked
summary: "..."
plan: []
files_changed: []
open_questions: []
next_gate: ""
```

The app does not rely on `files_changed`. It compares the files itself and records `actual_changes` in `last_report.json`.

To limit tokens, each run starts a new session, sends only the spec and approved parts, and runs ERC/DRC locally. Copper's tool definitions and results will probably still be the larger cost.

## 5. The screens

- **Spec:** project name, board size, mounting and enclosure, voltage rails, current, interfaces, layers, trace and via rules, fabrication, quantity, budget, and a list of features or changes.
- **Parts:** search by keyword and package. Results show LCSC number, MPN, package, stock, price and whether it is a JLCPCB basic part. Choose one part per role and add a constraint note if needed.
- **Execute:** plan or review, Apply, Run ERC/DRC, Undo last apply, and the report.

## 6. Modes

| Mode | Propose plan / review | Apply |
|---|---|---|
| review (default) | Read-only; no locked spec needed | Blocked |
| design | Read-only plan from the spec | Builds schematic and PCB |
| upgrade | Read-only plan for the listed features | Changes the existing design |

## 7. Safety and engineer control

Checked by the app:

- Apply needs a locked spec, an approved BOM and your confirmation.
- Only approved parts are sent to the AI.
- A snapshot is taken before every run.
- Read-only runs use OpenCode's `plan` agent, and changed KiCad files are restored.
- After Apply, new LCSC numbers outside the BOM and missing approved parts are reported.
- You are warned if KiCad lock files are present.

Only requested from the AI, not enforced: using Copper tools and keeping an upgrade within the listed features.

Limits: the read-only guard and Undo cover only KiCad files and library tables inside the project folder. The part check reads only symbol fields with LCSC or JLC in their name. The app never orders parts.

## 8. How to run

### Requirements

- Python 3 with Tkinter (on Linux, install `python3-tk`)
- KiCad 8 or newer, for `kicad-cli`
- OpenCode 1.x with a model provider set up and Copper MCP configured (2.x is untested)
- Internet access for the AI provider and parts search

### Install

```
python -m pip install "PySimpleGUI>=6,<7" PyYAML
python -m pip install --pre opencode-ai
```

### Start

Terminal 1, leave it running:

```
opencode serve --port 4096
```

Terminal 2, inside the app folder:

```
python app.py
```

Configure Copper in your global OpenCode config or in the KiCad project's `opencode.json`.

### First session

1. Use a copy of a project, or one tracked in git. Close it in KiCad.
2. Choose the folder and click **Open**. The AI line should show "AI ready" and Copper as connected.
3. Stay in review mode and click **Propose plan / review**.
4. Fill in the Spec tab and click **Lock spec**.
5. In Parts, search, select a result, enter a role and click **Use for role**. Repeat, then **Approve BOM**.
6. Set the mode to design or upgrade. Propose a plan, read it, then **Apply**.
7. Check `verify`, `bom_check` and `actual_changes` in the report, then inspect the board in KiCad.

For a new design, first create an empty project in KiCad.

### Optional settings (environment variables)

| Variable | Meaning | Default |
|---|---|---|
| `OPENCODE_URL` | AI server address | `http://127.0.0.1:4096` |
| `OPENCODE_MODEL` | `provider/model` to use | Server default |
| `KICAD_CLI` | Full path to `kicad-cli` | Found on PATH |

Windows PowerShell example:

```
$env:KICAD_CLI = "C:\Program Files\KiCad\<version>\bin\kicad-cli.exe"
```

macOS example:

```
export KICAD_CLI="/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli"
```

### Troubleshooting

| Problem | What to do |
|---|---|
| AI not available | Start `opencode serve`, and check `OPENCODE_URL`. Leave `OPENCODE_SERVER_PASSWORD` unset, as the app sends no password. |
| Copper missing or not connected | Run `opencode mcp list` and check your config. |
| Apply is greyed out | Lock the spec, approve the BOM and leave review mode. |
| Reply status is `unparsed` | The model did not return YAML. Read `raw` in the report or try another model. |
| A run does not finish | It may be waiting for a tool permission. Check your OpenCode permission settings. The app waits up to 30 minutes. |

## 9. Project data

Everything is stored in `<your KiCad project>/.design_agent/`:

| File | Content |
|---|---|
| `design_spec.yaml`, `approved_bom.json` | Your decisions |
| `approvals.json` | Fingerprints of what you approved |
| `task.yaml`, `reply.yaml` | Last request and answer |
| `last_report.json` | Answer plus the app's own checks |
| `task_history.jsonl` | One line per completed run |
| `erc.json`, `drc.json` | Full KiCad reports |
| `snapshots/`, `undo.json` | File copies and the Undo pointer |

## 10. Roadmap

| Phase | Status |
|---|---|
| 1. Spec format and Spec tab | Built |
| 2. AI connection with YAML exchange | Built |
| 3. KiCad project binding | Built |
| 4. Parts tab with LCSC search | Built |
| 5. Apply with snapshot and report | Built |
| 6. More suppliers, cost totals, plan versions | Planned |

Also planned: AI-suggested part candidates, file diffs, a board summary (nets, layers), "keep existing part" marking and a local search cache.

## 11. Success criteria

- Go from spec to parts to Apply without writing design prose.
- The same spec and BOM give the same design inputs in each request. AI answers can still differ between runs.
- KiCad stays the place to inspect and fine-tune.
- Each change can be followed through the report and snapshot.

Parts search uses jlcsearch, a community service. Confirm stock and datasheets on LCSC before ordering.