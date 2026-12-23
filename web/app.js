const state = {
  project: null,
  spec: {},
  bom: [],
  gates: { spec_locked: false, bom_approved: false, apply_ready: false },
  extractedProject: {},
  parts: new Map(),
  selected: new Set(),
  mode: "review",
  pendingCommunication: null,
  communicationHistory: [],
  communicationSignature: "",
};

const $ = (selector) => document.querySelector(selector);
const conversation = $("#conversation");

async function api(path, options = {}) {
  const headers = {
    "Content-Type": "application/json",
    "X-KiCad-Agent": "local-ui",
    "X-AI-Review": "true",
    ...(options.headers || {}),
  };
  const response = await fetch(path, {
    ...options,
    headers,
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || `Request failed (${response.status})`);
  return data;
}

let toastTimer;
function toast(message) {
  const element = $("#toast");
  element.textContent = message;
  element.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => element.classList.add("hidden"), 4800);
}

function setBusy(button, busy, label) {
  if (!button) return;
  if (busy) {
    button.dataset.wasDisabled = String(button.disabled);
    button.disabled = true;
  } else {
    button.disabled = button.dataset.wasDisabled === "true";
    delete button.dataset.wasDisabled;
  }
  if (label) {
    if (busy) {
      button.dataset.originalLabel = button.textContent;
      button.textContent = label;
    } else if (button.dataset.originalLabel) {
      button.textContent = button.dataset.originalLabel;
      delete button.dataset.originalLabel;
    }
  }
}

function applyStatus(data) {
  state.project = data.project;
  state.spec = data.spec || {};
  state.extractedProject = data.extracted_project || {};
  state.bom = data.bom || [];
  state.gates = data.gates || state.gates;
  state.mode = data.mode || state.mode;
  $("#active-project").textContent = state.project || "No project selected";
  $("#mode-chip").textContent = `${state.mode[0].toUpperCase()}${state.mode.slice(1)} mode`;
  $("#workflow-mode").value = state.mode;
  $("#ai-dot").classList.toggle("ready", Boolean(data.ai?.available));
  $("#ai-dot").classList.toggle("error", Boolean(data.ai && !data.ai.available));
  const ai = data.ai || {};
  $("#ai-status").textContent = ai.available
    ? `OpenCode ${ai.version || "ready"} · Copper ${ai.mcp?.copper || ai.mcp_error || "not listed"}`
    : ai.error || "Connect a project to check OpenCode";
  $("#spec-json").value = JSON.stringify(state.spec, null, 2);
  renderSpecFields(state.spec);
  renderProjectFacts(state.extractedProject);
  $("#spec-gate").textContent = state.gates.spec_locked ? "Spec locked" : "Spec not locked";
  $("#spec-gate").classList.toggle("gate-ready", Boolean(state.gates.spec_locked));
  updateGates();
  renderBom();
}

function renderSpecFields(spec) {
  const dimensions = String(spec.board_mm || "").match(/^\s*(\d+(?:\.\d+)?)\s*[xX×]\s*(\d+(?:\.\d+)?)\s*$/);
  $("#spec-width").value = dimensions?.[1] || "";
  $("#spec-height").value = dimensions?.[2] || "";
  $("#spec-layers").value = spec.layers || "";
  $("#spec-layer-names").value = Array.isArray(spec.layer_names) ? spec.layer_names.join(", ") : "";
  $("#spec-thickness").value = spec.board_thickness_mm ?? "";
  $("#spec-clearance").value = spec.min_track_clearance_mm ?? "";
  $("#spec-track-width").value = spec.min_track_width_mm ?? "";
  $("#spec-drill").value = spec.min_drill_diameter_mm ?? "";
}

function renderProjectFacts(facts) {
  const projectName = facts.project_name || "Project facts unavailable";
  const board = facts.board || {};
  const dimensions = board.width_mm && board.height_mm
    ? `${board.width_mm} × ${board.height_mm} mm`
    : "outline dimensions unavailable";
  const layers = facts.copper_layers?.length ? facts.copper_layers.join(", ") : "copper layers unavailable";
  const errors = facts.errors?.length ? ` · ${facts.errors.join(" ")}` : "";
  $("#project-facts").textContent = `${projectName} · ${dimensions} · ${layers}${errors}`;
}

function invalidateSpecApproval() {
  state.gates.spec_locked = false;
  state.gates.bom_approved = false;
  $("#spec-gate").textContent = "Spec changed · lock again";
  $("#spec-gate").classList.remove("gate-ready");
  updateGates();
}

function syncSpecFieldsToJson() {
  let spec;
  try { spec = JSON.parse($("#spec-json").value || "{}"); }
  catch { return; }
  const width = $("#spec-width").value.trim();
  const height = $("#spec-height").value.trim();
  spec.board_mm = width && height ? `${width} x ${height}` : "";
  spec.layers = $("#spec-layers").value.trim();
  spec.layer_names = $("#spec-layer-names").value.split(",").map((name) => name.trim()).filter(Boolean);
  spec.board_thickness_mm = $("#spec-thickness").value.trim();
  spec.min_track_clearance_mm = $("#spec-clearance").value.trim();
  spec.min_track_width_mm = $("#spec-track-width").value.trim();
  spec.min_drill_diameter_mm = $("#spec-drill").value.trim();
  $("#spec-json").value = JSON.stringify(spec, null, 2);
  invalidateSpecApproval();
}

function showInspector() {
  $("#ai-inspector").classList.remove("hidden");
}

function renderCommunicationHistory(history) {
  const signature = JSON.stringify(history);
  if (signature === state.communicationSignature) return;
  state.communicationSignature = signature;
  const container = $("#inspector-history");
  container.replaceChildren();
  for (const record of history.slice().reverse()) {
    const item = document.createElement("article");
    item.className = "communication-entry";
    const title = document.createElement("strong");
    title.textContent = `${record.operation} · ${record.status}`;
    const task = document.createElement("pre");
    task.textContent = record.task_yaml || "";
    const response = document.createElement("pre");
    response.textContent = record.error || record.response || "";
    item.append(title, task, response);
    container.append(item);
  }
}

async function pollCommunication() {
  try {
    const data = await api("/api/communication");
    const pending = data.pending;
    const changedRequest = pending && pending.id !== state.pendingCommunication?.id;
    state.communicationHistory = data.history || [];
    if (pending) {
      if (changedRequest) {
        state.pendingCommunication = pending;
        $("#inspector-task").value = pending.task_yaml;
        $("#inspector-response").textContent = pending.status === "sent"
          ? "Approved. Waiting for the AI response…"
          : "Review the YAML, edit if needed, then send or cancel.";
        showInspector();
      }
      const awaitingReview = pending.status === "awaiting";
      $("#inspector-status").textContent = `${pending.operation} · ${awaitingReview ? "waiting for approval" : "AI response in progress"}`;
      $("#inspector-send").disabled = !awaitingReview;
      $("#inspector-send").textContent = "Send to AI";
      $("#inspector-cancel").disabled = !awaitingReview;
      $("#open-ai-inspector").textContent = awaitingReview ? "AI communication · review" : "AI communication · working";
    } else {
      if (state.pendingCommunication) {
        const completed = state.communicationHistory.find((entry) => entry.id === state.pendingCommunication.id);
        if (completed) {
          $("#inspector-status").textContent = `${completed.operation} · ${completed.status}`;
          $("#inspector-response").textContent = completed.error || completed.response || completed.status;
          $("#inspector-task").value = completed.task_yaml || "";
        }
        state.pendingCommunication = null;
      }
      $("#inspector-send").disabled = true;
      $("#inspector-cancel").disabled = true;
      $("#open-ai-inspector").textContent = "AI communication";
      if (!state.communicationHistory.length) {
        $("#inspector-status").textContent = "No request awaiting review";
      }
    }
    renderCommunicationHistory(state.communicationHistory);
  } catch (error) {
    if (!pollCommunication.lastError) toast(`Communication inspector: ${error.message}`);
    pollCommunication.lastError = error.message;
  }
}

$("#open-ai-inspector").addEventListener("click", showInspector);
$("#close-ai-inspector").addEventListener("click", () => $("#ai-inspector").classList.add("hidden"));

$("#inspector-send").addEventListener("click", async () => {
  const pending = state.pendingCommunication;
  if (!pending) return;
  const button = $("#inspector-send");
  button.disabled = true;
  button.textContent = "Sending…";
  try {
    await api(`/api/communication/${encodeURIComponent(pending.id)}`, {
      method: "POST",
      body: JSON.stringify({ decision: "send", task_yaml: $("#inspector-task").value }),
    });
    $("#inspector-response").textContent = "Approved. Waiting for the AI response…";
    $("#inspector-cancel").disabled = true;
  } catch (error) {
    button.disabled = false;
    button.textContent = "Send to AI";
    toast(error.message);
  }
});

$("#inspector-cancel").addEventListener("click", async () => {
  const pending = state.pendingCommunication;
  if (!pending) return;
  try {
    await api(`/api/communication/${encodeURIComponent(pending.id)}`, {
      method: "POST",
      body: JSON.stringify({ decision: "cancel" }),
    });
    $("#inspector-response").textContent = "Request cancelled.";
    $("#inspector-send").disabled = true;
    $("#inspector-cancel").disabled = true;
  } catch (error) {
    toast(error.message);
  }
});

{
  const panel = $("#ai-inspector");
  const handle = $("#ai-inspector-handle");
  let drag = null;
  handle.addEventListener("pointerdown", (event) => {
    if (event.target.closest("button")) return;
    const rect = panel.getBoundingClientRect();
    drag = { x: event.clientX - rect.left, y: event.clientY - rect.top };
    handle.setPointerCapture(event.pointerId);
  });
  handle.addEventListener("pointermove", (event) => {
    if (!drag) return;
    panel.style.left = `${Math.max(0, Math.min(window.innerWidth - 160, event.clientX - drag.x))}px`;
    panel.style.top = `${Math.max(0, Math.min(window.innerHeight - 70, event.clientY - drag.y))}px`;
    panel.style.right = "auto";
  });
  handle.addEventListener("pointerup", () => { drag = null; });
  handle.addEventListener("pointercancel", () => { drag = null; });
}

setInterval(pollCommunication, 900);

function updateGates() {
  const list = $("#gate-list");
  list.replaceChildren();
  [
    ["Spec locked", state.gates.spec_locked],
    ["BOM approved", state.gates.bom_approved],
    ["Mode allows changes", state.mode !== "review"],
  ].forEach(([label, ready]) => {
    const item = document.createElement("span");
    item.className = `gate-item${ready ? " ok" : ""}`;
    item.textContent = `${ready ? "✓" : "○"} ${label}`;
    list.append(item);
  });
  $("#run-apply").disabled = !(state.gates.spec_locked && state.gates.bom_approved && state.mode !== "review");
  $("#run-plan").disabled = !state.project;
  $("#run-verify").disabled = !state.project;
  $("#run-undo").disabled = !state.project;
}

function addMessage(role, text) {
  const message = document.createElement("div");
  message.className = `chat-message ${role}`;
  const label = document.createElement("span");
  label.className = "message-label";
  label.textContent = role === "user" ? "YOU" : "DESIGN AGENT";
  const body = document.createElement("div");
  body.textContent = text;
  message.append(label, body);
  conversation.append(message);
  conversation.scrollTop = conversation.scrollHeight;
  return message;
}

function selectPart(identifier, checked, card) {
  if (checked) state.selected.add(identifier);
  else state.selected.delete(identifier);
  card.classList.toggle("selected", checked);
  $("#compare-parts").disabled = state.selected.size < 2;
  $("#add-selected-part").disabled = state.selected.size !== 1;
}

function renderPartCards(container, parts) {
  if (!parts?.length) return;
  const grid = document.createElement("div");
  grid.className = "parts-grid";
  for (const part of parts) {
    if (!part.lcsc) continue;
    state.parts.set(part.lcsc, part);
    const card = document.createElement("article");
    card.className = `part-card${state.selected.has(part.lcsc) ? " selected" : ""}`;
    const top = document.createElement("div");
    top.className = "part-top";
    const number = document.createElement("strong");
    number.className = "part-id";
    number.textContent = part.lcsc;
    const right = document.createElement("div");
    right.style.display = "flex";
    right.style.alignItems = "center";
    right.style.gap = "8px";
    if (part.basic) {
      const basic = document.createElement("span");
      basic.className = "basic-tag";
      basic.textContent = "BASIC";
      right.append(basic);
    }
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.className = "part-check";
    checkbox.checked = state.selected.has(part.lcsc);
    checkbox.setAttribute("aria-label", `Select ${part.lcsc}`);
    checkbox.addEventListener("change", () => selectPart(part.lcsc, checkbox.checked, card));
    right.append(checkbox);
    top.append(number, right);
    const mpn = document.createElement("div");
    mpn.className = "part-mpn";
    mpn.textContent = part.mpn || "Manufacturer part number unavailable";
    const stats = document.createElement("div");
    stats.className = "part-stats";
    [
      ["PACKAGE", part.package || "—"],
      ["STOCK", Number(part.stock || 0).toLocaleString()],
      ["UNIT PRICE", part.price == null ? "—" : String(part.price)],
      ["AI RANK", part.rank && part.rank <= (part.rank_count || 20) ? `#${part.rank}` : "—"],
    ].forEach(([label, value]) => {
      const item = document.createElement("div");
      const small = document.createElement("small");
      small.textContent = label;
      const strong = document.createElement("strong");
      strong.textContent = value;
      item.append(small, strong);
      stats.append(item);
    });
    const note = document.createElement("p");
    note.className = "part-note";
    note.textContent = part.ai_note || part.alternative_reason || "";
    card.append(top, mpn, stats, note);
    grid.append(card);
  }
  container.append(grid);
}

function showPartResults(parts, target = $("#parts-results")) {
  if (target === $("#parts-results")) target.replaceChildren();
  renderPartCards(target, parts);
  $("#parts-count").textContent = `${parts.length} catalog result${parts.length === 1 ? "" : "s"}`;
  $("#compare-parts").disabled = state.selected.size < 2;
  $("#add-selected-part").disabled = state.selected.size !== 1;
}

function renderBom() {
  const container = $("#bom-list");
  container.replaceChildren();
  if (!state.bom.length) {
    container.textContent = "No parts selected yet.";
    container.classList.add("muted");
    return;
  }
  container.classList.remove("muted");
  state.bom.forEach((part) => {
    const row = document.createElement("div");
    row.className = "bom-row";
    const role = document.createElement("strong");
    role.textContent = part.role || "";
    const partNumber = document.createElement("span");
    partNumber.textContent = `${part.lcsc || ""} · ${part.mpn || ""}`;
    const packageName = document.createElement("span");
    packageName.textContent = part.package || "";
    const remove = document.createElement("button");
    remove.className = "bom-remove";
    remove.textContent = "Remove";
    remove.addEventListener("click", async () => {
      try {
        const data = await api(`/api/bom/${encodeURIComponent(part.role)}`, { method: "DELETE" });
        state.bom = data.bom;
        state.gates = data.gates;
        renderBom();
        updateGates();
      } catch (error) { toast(error.message); }
    });
    row.append(role, partNumber, packageName, remove);
    container.append(row);
  });
}

async function loadStatus() {
  try { applyStatus(await api("/api/status")); }
  catch (error) { toast(error.message); }
}

$("#browse-project").addEventListener("click", async () => {
  const button = $("#browse-project");
  setBusy(button, true, "Opening…");
  try {
    const result = await api("/api/project/browse", {
      method: "POST",
      body: JSON.stringify({ initial_dir: $("#project-path").value.trim() }),
    });
    if (result.path) $("#project-path").value = result.path;
  } catch (error) { toast(error.message); }
  finally { setBusy(button, false); }
});

$("#open-project").addEventListener("click", async () => {
  const button = $("#open-project");
  setBusy(button, true, "Connecting…");
  try {
    const data = await api("/api/project/open", {
      method: "POST",
      body: JSON.stringify({ path: $("#project-path").value.trim(), password: $("#password").value }),
    });
    applyStatus(data);
    toast(data.ai?.available ? "Project connected." : `Project opened. ${data.ai?.error || "OpenCode is unavailable."}`);
  } catch (error) { toast(error.message); }
  finally { setBusy(button, false); }
});

$("#new-project-toggle").addEventListener("click", () => $("#new-project-panel").classList.toggle("hidden"));
$("#create-project").addEventListener("click", async () => {
  const path = $("#new-project-path").value.trim();
  const name = $("#new-project-name").value.trim();
  if (!path || !name) return toast("Enter a new project folder and project name.");
  if (!confirm(`Ask Copper to create "${name}" in:\n${path}\n\nContinue?`)) return;
  const button = $("#create-project");
  setBusy(button, true, "Creating…");
  try {
    const data = await api("/api/project/create", {
      method: "POST",
      body: JSON.stringify({ path, name, password: $("#password").value }),
    });
    applyStatus(data);
    $("#project-path").value = path;
    $("#new-project-panel").classList.add("hidden");
    toast("New KiCad project created. Review and complete its specification.");
  } catch (error) {
    toast(`Project creation failed: ${error.message}`);
    addMessage("assistant", `Project creation failed: ${error.message}`);
  }
  finally { setBusy(button, false); }
});

$("#chat-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = $("#chat-message");
  const message = input.value.trim();
  if (!message) return;
  input.value = "";
  addMessage("user", message);
  const button = event.submitter;
  setBusy(button, true, "Thinking…");
  try {
    const result = await api("/api/message", { method: "POST", body: JSON.stringify({ message }) });
    const response = addMessage("assistant", result.message || "Review the structured result below.");
    if (result.action === "create_project") {
      $("#new-project-panel").classList.remove("hidden");
      $("#new-project-path").focus();
    }
    if (result.parts?.length) renderPartCards(response, result.parts);
    if (result.unresolved?.length) {
      const unresolved = result.unresolved.map((part) => `${part.identifier}: no exact LCSC catalog match`).join("\n");
      const note = document.createElement("p");
      note.className = "part-note";
      note.textContent = unresolved;
      response.append(note);
    }
    if (result.action === "design_request" && result.intent?.feature_request) {
      try {
        const spec = JSON.parse($("#spec-json").value || "{}");
        const features = Array.isArray(spec.features) ? spec.features : [];
        features.push(result.intent.feature_request);
        spec.features = features;
        $("#spec-json").value = JSON.stringify(spec, null, 2);
        if (result.intent.mode) $("#workflow-mode").value = result.intent.mode;
        toast("Request added as an editable spec suggestion. Review and lock it before planning.");
      } catch { toast("Review the design request and update the spec manually."); }
    }
  } catch (error) { addMessage("assistant", `The request failed: ${error.message}`); }
  finally { setBusy(button, false); }
});

$("#chat-message").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    $("#chat-form").requestSubmit();
  }
});

document.querySelectorAll(".prompt-example").forEach((button) => {
  button.addEventListener("click", () => {
    $("#chat-message").value = button.textContent;
    $("#chat-message").focus();
  });
});

$("#parts-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.submitter;
  setBusy(button, true, "Searching…");
  $("#parts-results").replaceChildren();
  try {
    const data = await api("/api/parts/search", {
      method: "POST",
      body: JSON.stringify({ query: $("#parts-query").value.trim(), package: $("#parts-package").value.trim() }),
    });
    state.parts.clear();
    state.selected.clear();
    document.querySelectorAll(".part-check").forEach((checkbox) => {
      checkbox.checked = false;
      checkbox.closest(".part-card")?.classList.remove("selected");
    });
    showPartResults(data.parts || []);
    $("#parts-count").textContent = `${(data.parts || []).length} catalog result${(data.parts || []).length === 1 ? "" : "s"}`;
  } catch (error) { toast(error.message); }
  finally { setBusy(button, false); }
});

$("#compare-parts").addEventListener("click", async () => {
  const identifiers = [...state.selected];
  if (identifiers.length < 2) return;
  setBusy($("#compare-parts"), true, "Comparing…");
  try {
    const data = await api("/api/parts/compare", { method: "POST", body: JSON.stringify({ identifiers }) });
    $("#parts-results").replaceChildren();
    const notice = $("#parts-message");
    notice.textContent = data.message;
    notice.classList.remove("hidden");
    showPartResults(data.parts || []);
  } catch (error) { toast(error.message); }
  finally { setBusy($("#compare-parts"), false); }
});

$("#add-selected-part").addEventListener("click", async () => {
  const role = $("#part-role").value.trim();
  if (state.selected.size !== 1) return toast("Select exactly one part to add. Select multiple parts to compare.");
  const identifier = [...state.selected][0];
  if (!role) return toast("Enter the circuit role for this part.");
  try {
    const data = await api("/api/bom", {
      method: "POST",
      body: JSON.stringify({ identifier, role, note: $("#part-note").value.trim() }),
    });
    state.bom = data.bom;
    state.gates = data.gates;
    renderBom();
    updateGates();
    toast(`${identifier} added to the draft BOM.`);
  } catch (error) { toast(error.message); }
});

$("#approve-bom").addEventListener("click", async () => {
  try {
    const data = await api("/api/bom/approve", { method: "POST", body: "{}" });
    state.bom = data.bom;
    state.gates = data.gates;
    renderBom();
    updateGates();
    toast("BOM approved for the locked specification.");
  } catch (error) { toast(error.message); }
});

$("#lock-spec").addEventListener("click", async () => {
  try {
    syncSpecFieldsToJson();
    const spec = JSON.parse($("#spec-json").value);
    const data = await api("/api/spec", { method: "PUT", body: JSON.stringify({ spec }) });
    state.spec = data.spec;
    state.gates = data.gates;
    $("#spec-gate").textContent = "Spec locked";
    $("#spec-gate").classList.add("gate-ready");
    updateGates();
    toast("Specification saved and locked.");
  } catch (error) { toast(error instanceof SyntaxError ? "The specification is not valid JSON." : error.message); }
});

$("#spec-json").addEventListener("input", () => {
  try { renderSpecFields(JSON.parse($("#spec-json").value)); }
  catch { /* The operator may still be editing incomplete JSON. */ }
  invalidateSpecApproval();
});

["#spec-width", "#spec-height", "#spec-layers", "#spec-layer-names", "#spec-thickness",
  "#spec-clearance", "#spec-track-width", "#spec-drill"].forEach((selector) => {
  $(selector).addEventListener("input", syncSpecFieldsToJson);
});

$("#refresh-project-spec").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  setBusy(button, true, "Reading…");
  try {
    const data = await api("/api/project/spec/refresh", { method: "POST", body: "{}" });
    state.spec = data.spec;
    state.extractedProject = data.extracted_project;
    $("#spec-json").value = JSON.stringify(state.spec, null, 2);
    renderSpecFields(state.spec);
    renderProjectFacts(state.extractedProject);
    invalidateSpecApproval();
    toast("KiCad board facts refreshed. Review the editable specification.");
  } catch (error) { toast(error.message); }
  finally { setBusy(button, false); }
});

$("#workflow-mode").addEventListener("change", async (event) => {
  state.mode = event.target.value;
  $("#mode-chip").textContent = `${state.mode[0].toUpperCase()}${state.mode.slice(1)} mode`;
  updateGates();
});

async function runWorkflow(action) {
  const mode = $("#workflow-mode").value;
  const confirmApply = action !== "apply" || confirm(
    "Allow the agent to edit KiCad files in this project? A snapshot will be taken first. Close the project in KiCad before continuing.");
  if (!confirmApply) return;
  const button = action === "plan" ? $("#run-plan") : $("#run-apply");
  setBusy(button, true, action === "plan" ? "Planning…" : "Applying…");
  try {
    const data = await api("/api/workflow/run", {
      method: "POST",
      body: JSON.stringify({ action, mode, confirm: action === "apply" }),
    });
    $("#report").textContent = yamlToText(data.report);
    state.gates = data.gates;
    state.mode = mode;
    updateGates();
    toast(action === "plan" ? "Plan completed. Review the report before applying." : "Apply completed. Inspect the report and verify in KiCad.");
  } catch (error) { toast(error.message); }
  finally { setBusy(button, false); }
}

function yamlToText(value) {
  return JSON.stringify(value, null, 2);
}

$("#run-plan").addEventListener("click", () => runWorkflow("plan"));
$("#run-apply").addEventListener("click", () => runWorkflow("apply"));

$("#run-verify").addEventListener("click", async () => {
  try {
    const data = await api("/api/workflow/verify", { method: "POST", body: "{}" });
    $("#report").textContent = yamlToText(data.report);
    toast("ERC / DRC check finished.");
  } catch (error) { toast(error.message); }
});

$("#run-undo").addEventListener("click", async () => {
  if (!confirm("Restore project design files from the snapshot before the last Apply?")) return;
  try {
    const data = await api("/api/workflow/undo", { method: "POST", body: JSON.stringify({ confirm: true }) });
    $("#report").textContent = yamlToText(data);
    toast("Project files restored from the snapshot.");
  } catch (error) { toast(error.message); }
});

document.querySelectorAll(".nav-item").forEach((button) => {
  button.addEventListener("click", () => {
    document.querySelectorAll(".nav-item").forEach((item) => item.classList.toggle("active", item === button));
    document.querySelectorAll(".panel").forEach((panel) => panel.classList.toggle("active", panel.id === `panel-${button.dataset.panel}`));
  });
});

loadStatus();
