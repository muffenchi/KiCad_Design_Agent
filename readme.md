# KiCad Design Agent

A local FastAPI web app between you, OpenCode, Copper MCP, and your KiCad project. It turns natural-language part and design requests into structured workflows, enriches part suggestions with LCSC catalog data, and keeps project edits behind explicit approval gates.

The app runs on `127.0.0.1` and opens in your browser. It sends prompts and selected project context to the OpenCode server and model provider you configure; it does not use a separate hosted application service. A live end-to-end run with your OpenCode/Copper setup has not yet been verified, so start with a copy of a project.

Repository ignore rules exclude Python bytecode, logs, and local test files. The test suite remains in your local `tests/` folder but is not tracked by Git.

## 1. Goal

Keep the engineer in control while making OpenCode useful from one app:

- Ask questions about the selected KiCad project through OpenCode and Copper MCP.
- Classify requests into concise answers, LCSC searches, part alternatives/comparisons, or editable design requests.
- Enrich suggested parts with catalog data; the AI does not invent price or stock information.
- Make design changes through approved, repeatable Spec/Parts/Execute steps.
- Keep review, snapshots, and confirmation in front of file-changing actions.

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
┌─────────────────────────────────────┐
│ Browser · FastAPI                    │  Chat, Parts, Spec, Review/Apply
└──────────────────┬──────────────────┘
┌──────────────────▼──────────────────┐
│ app.py · structured workflows       │
│ core.py · LCSC, gates, snapshots     │──▶ jlcsearch · kicad-cli
│ ai.py · YAML protocol                │
└──────────────────┬──────────────────┘
                   │ OpenCode v2 HTTP API
┌──────────────────▼──────────────────┐
│ opencode serve + Copper MCP           │──▶ KiCad project files
└─────────────────────────────────────┘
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

The app does not rely on `files_changed`. It compares the files itself and records `actual_changes` in `last_report.json`. Chat requests and AI part reviews use YAML contracts; the app separately performs LCSC search and exact identifier lookups.

Each structured design run starts a fresh session and sends only the spec and approved parts. Chat follow-ups reuse a session for the selected project. ERC/DRC runs locally. Copper's tool definitions and results will probably still be the larger cost.

## 5. The web workspace

- **Agent chat:** ask project questions, describe new designs/upgrades, or request part searches and alternatives. A design request becomes an editable spec suggestion; it is not applied automatically.
- **Parts finder:** search by keyword, package, LCSC number, or MPN. Compare selected catalog records with AI rationale, then add a part to a draft BOM with its design role.
- **Project parts:** inspect schematic components and supplier candidates. **Use this** stages a candidate in the BOM, **Evaluate this part** requests a read-only review, and **Update schematic** stages a replacement request for the selected references.
- **Design spec:** KiCad board dimensions, copper layers, and available routing constraints are extracted on project open. Edit the width, height, layer count/names, and other constraints before locking the spec.
- **Review & apply:** run a read-only plan, apply only after the spec and BOM are approved, run local ERC/DRC, or restore the previous apply snapshot.
- **New project:** ask in chat to create a new KiCad project, then enter a new/empty destination folder and project name in the panel that opens. Confirm **Create with Copper** to initialize it. This requires a working Copper `project_create` tool and its permission; if unavailable, create the empty KiCad project in KiCad first and open that folder.
- **AI communication inspector:** a movable, resizable window shows each outgoing YAML task before the AI receives it. Edit and send, or cancel; responses and recent exchanges remain visible in the window for the current app session.

## 6. Modes

| Mode | Propose plan / review | Apply |
|---|---|---|
| review (default) | Read-only; no locked spec needed | Blocked |
| design | Read-only plan from the spec | Builds schematic and PCB |
| upgrade | Read-only plan for the listed features | Changes the existing design |

## 7. Safety and engineer control

Checked by the app:

- Apply needs a locked spec, an approved BOM and your confirmation.
- Part substitution actions only stage BOM/spec changes. Updating the schematic still requires locking the spec, approving the BOM, reviewing a plan, and explicitly confirming Apply.
- Only approved parts are sent to the AI.
- A snapshot is taken before every run.
- Read-only runs use OpenCode's `plan` agent, and changed KiCad files are restored.
- Chat uses the `plan` agent and restores changed KiCad design files after each turn.
- After Apply, new LCSC numbers outside the BOM and missing approved parts are reported.
- You are warned if KiCad lock files are present.

Only requested from the AI, not enforced: using Copper tools and keeping an upgrade within the listed features.

Limits: the read-only guard and Undo cover only KiCad files and library tables inside the project folder. The part check reads only symbol fields with LCSC or JLC in their name. The app never orders parts.

## 8. How to run

### Requirements

- Python 3.10 or newer
- KiCad 8 or newer (for local `kicad-cli` ERC/DRC checks)
- OpenCode v2 with a model provider set up
- Copper KiCad MCP configured in the selected project or OpenCode's global config
- Internet access for the AI provider and LCSC search

### Install

```
python -m pip install -r requirements.txt
```

### Start

1. Put the Copper MCP configuration in the KiCad project folder as `opencode.json` (or configure Copper globally):

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "copper": {
        "type": "local",
        "command": ["npx", "-y", "copper-kicad"]
      }
    }
  }
}
```

2. In PowerShell, start the OpenCode HTTP server and leave it running. OpenCode v2 prints a server password when it starts; enter it in the web app's masked password field. Do not post or commit it. The selected project directory will be sent by the app on each request:

```
cd "C:\Users\<you>\Documents\KiCad\project\radio\avax"
opencode serve --port 4096
```

3. In another PowerShell window, launch the web app:

```
cd "C:\Users\<you>\Documents\PlatformIO\Projects\KiCad_Design_Agent"
python app.py
```

4. Open `http://127.0.0.1:8000` in your browser. Click **Browse…** to choose the KiCad project folder (the directory containing `.kicad_pro` and any project-level `opencode.json`), enter the OpenCode password, and click **Open project**. The picker is a native folder dialog on the computer running this local app. Start `opencode serve` from the same project folder so OpenCode loads that project's MCP configuration. The status line reports OpenCode and Copper connection state. `opencode-py "..."` is a separate CLI test; this app talks to the authenticated OpenCode v2 HTTP API at `/api`.

### First session

1. Use a copy of a project, or one tracked in git. Close it in KiCad.
2. Open the folder in the web app. The status should show OpenCode and Copper.
3. In **Agent chat**, enter a question. Requests are read-only and use the selected project's MCP context.
4. Stay in review mode and click **Propose plan / review**.
5. Fill in the Spec tab and click **Lock spec**.
6. In Parts, search, select a result, enter a role and click **Use for role**. Repeat, then **Approve BOM**.
7. Set the mode to design or upgrade. Propose a plan, read it, then **Apply**.
8. Check `verify`, `bom_check` and `actual_changes` in the report, then inspect the board in KiCad.

For a new design, use **New project** to ask Copper to initialize the selected empty folder. This requires Copper's `project_create` capability. If it is unavailable or not permitted, create an empty KiCad project in KiCad, then open its folder in the app.

### Optional settings (environment variables)

| Variable | Meaning | Default |
|---|---|---|
| `OPENCODE_URL` | AI server address | `http://127.0.0.1:4096` |
| `OPENCODE_SERVER_USERNAME` | OpenCode v2 server username | `opencode` |
| `OPENCODE_SERVER_PASSWORD` | OpenCode v2 server password; can instead be entered in the browser | Empty |
| `OPENCODE_MODEL` | `provider/model` to use | Server default |
| `KICAD_CLI` | Full path to `kicad-cli` | Found on PATH or standard Windows KiCad installation |
| `KICAD_AGENT_PORT` | Local web app port | `8000` |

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
| AI not available | Check `%LOCALAPPDATA%\KiCadDesignAgent\app.log`. Start `opencode serve --port 4096`, enter its printed password in the browser, and check `OPENCODE_URL`. |
| Port 4096 may be used by another app | In PowerShell, run `$listener = Get-NetTCPConnection -LocalPort 4096 -State Listen -ErrorAction SilentlyContinue; if ($listener) { Get-Process -Id $listener.OwningProcess } else { 'No listener on port 4096' }`. If it is another app, stop only the process you identify and intend to stop, or choose another port and set `OPENCODE_URL` to match. |
| Copper missing or not connected | Run `opencode mcp list` and check your config. |
| Apply is disabled | Lock the spec, approve the BOM and choose design or upgrade mode. |
| Reply status is `unparsed` | The model did not return YAML. Read `raw` in the report or try another model. |
| A run does not finish | It may be waiting for a tool permission. Check your OpenCode permission settings. The app waits up to 30 minutes. |

The rotating application log is `%LOCALAPPDATA%\KiCadDesignAgent\app.log` on Windows. Each API operation also starts a separate timestamped log in this repository's `logs/` folder. Those run logs include OpenCode request stages, HTTP statuses and errors, but do not include passwords, prompts or AI answers. The communication inspector keeps request/response text in app memory for the current session; it does not add it to the diagnostic logs.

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
## 12. Project parts and supplier APIs

The **Project parts** screen exports the part list with `kicad-cli`, groups it, and shows supplier data for the part you click. Each exact supplier candidate has **Use this** (stage in the BOM), **Evaluate this part** (read-only AI review), and **Update schematic** (stage a replacement for the selected references). On opening the project, **Design spec** reads the board outline and copper layer stack from KiCad; re-read after changing the board in KiCad. On Windows, the app auto-detects KiCad under `Program Files`; elsewhere, put `kicad-cli` on `PATH` or set `KICAD_CLI`. Select the folder containing the project's `.kicad_pro` and `.kicad_sch` files. **Find equivalent** uses no AI for resistors and capacitors (a value and size search, so check ratings yourself). Other parts use one AI request, and each suggested number is looked up at the supplier.

Set these before `python app.py`. LCSC needs no key.

| Supplier | Variables | Optional |
|---|---|---|
| DigiKey | `DIGIKEY_CLIENT_ID`, `DIGIKEY_CLIENT_SECRET` | `DIGIKEY_SITE`, `DIGIKEY_CURRENCY` (NZ, NZD) |
| Mouser | `MOUSER_API_KEY` | |
| element14 | `ELEMENT14_API_KEY` | `ELEMENT14_STORE` (nz.element14.com) |

Read-only requests no longer restore files automatically. If files change, you are told where the earlier copies are.