let wbPart = null;

function el(tag, text, parent) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = text;
  if (parent) parent.append(node);
  return node;
}

function link(label, url, parent) {
  if (!/^https?:\/\//.test(url || "")) return;
  const a = el("a", label, parent);
  a.href = url;
  a.target = "_blank";
  a.rel = "noreferrer";
  parent.append(" ");
}

async function loadParts() {
  try {
    const { groups } = await api("/api/project/parts");
    const table = $("#wb-parts");
    table.replaceChildren();
    const head = el("tr", null, table);
    ["Refs", "Qty", "Value", "Footprint", "LCSC", "MPN"].forEach((h) => el("th", h, head));
    for (const [kind, rows] of Object.entries(groups)) {
      el("th", kind, el("tr", null, table)).colSpan = 6;
      rows.forEach((part) => {
        const row = el("tr", null, table);
        row.dataset.part = "1";
        row.tabIndex = 0;
        [part.refs, part.qty, part.value, part.footprint, part.lcsc || "—", part.mpn || "—"]
          .forEach((v) => el("td", v, row));
        const choose = () => {
          wbPart = { ...part, kind };
          $("#wb-title").textContent = `${part.refs} · ${part.value}`;
          $("#wb-result").replaceChildren();
          $("#wb-detail").classList.remove("hidden");
        };
        row.addEventListener("click", choose);
        row.addEventListener("keydown", (e) => { if (e.key === "Enter") choose(); });
      });
    }
  } catch (error) { toast(error.message); }
}

function showRecords(parts, title) {
  const table = $("#wb-result");
  table.replaceChildren();
  const line = (label, value) => {
    const row = el("tr", null, table);
    el("th", label, row);
    parts.forEach((p) => {
      const cell = el("td", null, row);
      const v = value(p);
      if (v instanceof Function) v(cell);
      else cell.textContent = v ?? "—";
    });
  };
  if (!parts.length) return el("td", "No results.", el("tr", null, table));
  line(title, (p) => p.mpn);
  [["Maker", "maker"], ["Description", "description"], ["Supplier number", "sku"], ["Stock", "stock"], ["Unit price", "price"]]
    .forEach(([label, key]) => line(label, (p) => p[key] || p[key] === 0 ? p[key] : "—"));
  [...new Set(parts.flatMap((p) => Object.keys(p.params || {})))]
    .forEach((name) => line(name, (p) => p.params?.[name] ?? "—"));
  if (parts.some((p) => p.pros || p.cons)) {
    line("AI pro (check datasheet)", (p) => p.pros);
    line("AI con (check datasheet)", (p) => p.cons);
  }
  line("Links", (p) => (cell) => { link("Product", p.url, cell); link("Datasheet", p.datasheet, cell); });
  line("Operator actions", (part) => (cell) => {
    if (!part.mpn || part.mpn.startsWith("Current:")) {
      cell.textContent = "Select a supplier candidate to stage a decision.";
      return;
    }
    const actions = [
      ["Use this", "use", "button button-secondary"],
      ["Evaluate this part", "evaluate", "button button-secondary"],
      ["Update schematic", "update_schematic", "button button-danger"],
    ];
    for (const [label, action, className] of actions) {
      const button = el("button", label, cell);
      button.type = "button";
      button.className = className;
      button.addEventListener("click", () => runPartAction(part, action, button));
    }
  });
}

function partRequest(candidate) {
  return {
    supplier: $("#wb-supplier").value,
    sku: candidate.sku || "",
    mpn: candidate.mpn || "",
    maker: candidate.maker || "",
    description: candidate.description || "",
    value: wbPart?.value || "",
    footprint: candidate.package || candidate.params?.Package || candidate.params?.package ||
      candidate.footprint || wbPart?.footprint || "",
    kind: wbPart?.kind || "",
    component_kind: wbPart?.kind || "",
    references: wbPart?.refs || "",
    current_mpn: wbPart?.mpn || "",
    current_lcsc: wbPart?.lcsc || "",
    note: $("#wb-note").value.trim(),
    price: candidate.price ?? null,
    stock: candidate.stock ?? null,
    url: candidate.url || "",
    datasheet: candidate.datasheet || "",
    params: candidate.params || {},
  };
}

async function runPartAction(candidate, action, button) {
  if (!wbPart) return;
  const request = partRequest(candidate);
  if (action === "evaluate") {
    button.disabled = true;
    $("#wb-evaluation").classList.add("hidden");
    try {
      const data = await api("/api/part/evaluate", { method: "POST", body: JSON.stringify(request) });
      $("#wb-evaluation").textContent = JSON.stringify(data.evaluation, null, 2);
      $("#wb-evaluation").classList.remove("hidden");
      $("#wb-message").textContent = `Read-only assessment for ${wbPart.refs}. Verify all unknowns against the datasheet.`;
    } catch (error) { toast(error.message); }
    finally { button.disabled = false; }
    return;
  }

  const label = action === "use" ? "use" : "stage a schematic replacement for";
  if (action === "update_schematic" &&
      !confirm(`Stage ${candidate.mpn} as a replacement for ${wbPart.refs}?\n\nThis does not edit KiCad files. The spec, BOM, plan, and Apply gates still apply.`)) return;
  button.disabled = true;
  try {
    const data = await api("/api/part/decision", {
      method: "POST",
      body: JSON.stringify({
        action,
        references: wbPart.refs,
        target_value: wbPart.value,
        target_footprint: wbPart.footprint,
        ...request,
      }),
    });
    state.bom = data.bom || state.bom;
    state.gates = data.gates || state.gates;
    renderBom();
    updateGates();
    if (data.spec) {
      state.spec = data.spec;
      $("#spec-json").value = JSON.stringify(state.spec, null, 2);
      renderSpecFields(state.spec);
      invalidateSpecApproval();
    }
    if (data.mode) {
      state.mode = data.mode;
      $("#workflow-mode").value = data.mode;
      $("#mode-chip").textContent = `${data.mode[0].toUpperCase()}${data.mode.slice(1)} mode`;
      updateGates();
    }
    if (data.evaluation) {
      $("#wb-evaluation").textContent = JSON.stringify(data.evaluation, null, 2);
      $("#wb-evaluation").classList.remove("hidden");
    }
    $("#wb-message").textContent = data.message || `Candidate staged to ${label} ${wbPart.refs}.`;
    toast(data.message || `Candidate staged for ${wbPart.refs}.`);
  } catch (error) { toast(error.message); }
  finally { button.disabled = false; }
}

async function ask(path, button, title) {
  if (!wbPart) return;
  const part = wbPart;
  button.disabled = true;
  $("#wb-message").textContent = "Working…";
  try {
    const body = { ...partRequest(part), ...part, supplier: $("#wb-supplier").value, note: $("#wb-note").value };
    const { parts } = await api(path, { method: "POST", body: JSON.stringify(body) });
    if (part === wbPart) showRecords(parts, title);
  } catch (error) { toast(error.message); }
  finally { button.disabled = false; $("#wb-message").textContent = ""; }
}

$("#wb-load").addEventListener("click", loadParts);
$("#wb-info").addEventListener("click", (e) => ask("/api/supplier/search", e.target, "Match"));
$("#wb-equivalent").addEventListener("click", (e) => ask("/api/equivalent", e.target, "Option"));
api("/api/suppliers").then((list) => {
  for (const [name, ready] of Object.entries(list)) {
    const option = el("option", ready ? name : `${name} (needs API key)`, $("#wb-supplier"));
    option.value = name;
    option.disabled = !ready;
  }
}).catch((error) => toast(error.message));