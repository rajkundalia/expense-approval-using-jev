"use strict";
window.JevUI = (() => {
  const byId = (id) => document.getElementById(id);
  const gate = window.JevReads.createGate();
  const state = { employee: "", claim: null, date: "", offset: 0, previous: [] };
  function node(tag, text, className) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = String(text);
    if (className) element.className = className;
    return element;
  }
  function message(panel, text, className) {
    panel.replaceChildren(node("p", text, className));
  }
  function values(parent, entries) {
    const list = node("dl");
    for (const [label, value] of entries) {
      list.append(node("dt", label), node("dd", value === null || value === undefined ? "Not available" : value));
    }
    parent.append(list);
  }
  function status(anchor) {
    return anchor.status === null ? "No completed decision recorded" : anchor.status === "PROCESSABLE" ? "PROCESSABLE — eligible for processing, not paid" : anchor.status;
  }
  function renderCurrent(panel, claim) {
    panel.replaceChildren(node("h3", status(claim.anchor)));
    panel.append(node("p", claim.message));
    if (claim.anchor.status === null || claim.reason_code === "REVISION_ADMITTED_PENDING_EVALUATION") {
      panel.append(node("p", "No completed decision recorded. No automatic background completion is promised.", "notice"));
    }
    if (claim.benefits_team_guidance) panel.append(node("p", claim.benefits_team_guidance, "notice"));
    values(panel, [["Claim ID", claim.anchor.claim_id], ["Reason", claim.reason_code], ["Submitted", claim.submitted_at], ["Original submission date", claim.original_submission_date], ["Evidence version", claim.anchor.evidence_version], ["State version", claim.anchor.state_version], ["Evidence support", claim.evidence_support]]);
    panel.append(node("h3", "Current evidence · INR"));
    values(panel, Object.entries(claim.evidence).map(([key, value]) => [key.replaceAll("_", " "), value]));
    panel.append(node("h3", "Separate response counters"));
    values(panel, Object.entries(claim.counters).map(([key, value]) => [key.replaceAll("_", " "), `${value.used} / ${value.limit}`]));
    panel.append(node("h3", "Context and outstanding obligation"));
    const context = claim.context;
    values(panel, [["Context mode", context.mode], ["Context reason", context.reason_code], ["Retained semantic attribution", context.last_semantic_decision_attribution], ["Active inability report", context.active_inability_operation_id]]);
    if (context.obligation) {
      const obligation = context.obligation;
      values(panel, [["Action", obligation.action], ["Reason", obligation.reason_code], ["Outstanding question", obligation.question_text], ["Question revision", obligation.question_revision], ...Object.entries(obligation.fields)]);
    } else panel.append(node("p", "No outstanding obligation is projected."));
    panel.append(node("h3", "Server-projected action availability"), node("p", "Availability is a snapshot and may require candidate validation. Use the explicit controls in Employee actions."));
    const actions = node("ul");
    for (const action of claim.actions) actions.append(node("li", `${action.action}: ${action.available ? "Available" : "Unavailable"}${action.reason_code ? ` · ${action.reason_code}` : ""}${action.requires_candidate_validation ? " · Candidate validation required" : ""}`));
    panel.append(actions);
    if (claim.technical_retry) {
      values(panel, [["Named retry stage", claim.technical_retry.question_kind], ["Failed evaluation", claim.technical_retry.failed_evaluation_id], ["Retry applicability", claim.technical_retry.applicability], ["Retry reason", claim.technical_retry.reason_code]]);
    }
  }
  function renderAllowances(panel, data) {
    panel.replaceChildren(node("p", `${data.employee_id} · invoice date ${data.invoice_date} · ${data.currency}. No allowance is reserved.`));
    const wrap = node("div", undefined, "table-wrap");
    const table = node("table");
    table.append(node("caption", "Server-projected allowance balances"));
    const head = node("tr");
    for (const title of ["Category", "Period", "Cap · INR", "Consumed · INR", "Remaining · INR"]) {
      const cell = node("th", title); cell.scope = "col"; head.append(cell);
    }
    const thead = node("thead"); thead.append(head); table.append(thead);
    const body = node("tbody");
    for (const item of data.items) {
      const row = node("tr");
      const period = item.period_kind === null ? "No fixed-cap period" : `${item.period_kind} ${item.year}${item.month === null ? "" : `-${String(item.month).padStart(2, "0")}`}`;
      for (const value of [item.category, period, item.cap === null ? "Uncapped" : item.cap, item.consumed === null ? "Not applicable" : item.consumed, item.remaining === null ? "Not applicable" : item.remaining]) row.append(node("td", value));
      body.append(row);
    }
    table.append(body); wrap.append(table); panel.append(wrap);
  }
  async function read(panelName, key, path, render) {
    const panel = byId(`${panelName}-body`);
    const current = gate.begin(panelName, key);
    message(panel, "Loading…");
    panel.setAttribute("aria-busy", "true");
    try {
      const data = await window.JevReads.get(path);
      if (current()) render(panel, data);
    } catch (error) {
      if (current()) message(panel, `Read failed: ${error.message} Use Refresh reads to try again.`, "error");
    } finally {
      if (current()) panel.setAttribute("aria-busy", "false");
    }
  }
  function clear() {
    window.JevCommandUI?.setClaim(null);
    for (const name of ["claims", "current", "allowances", "history", "decision-details"]) {
      const panel = byId(`${name}-body`);
      panel.setAttribute("aria-busy", "false");
      message(panel, ["current", "history", "decision-details"].includes(name) ? "Select a claim to view current details, History and Decision Details." : "Choose an employee to load this view.");
    }
  }
  function renderClaims(panel, page) {
    panel.replaceChildren(node("p", `Employee ${state.employee} · offset ${page.offset}`));
    if (!page.items.length) panel.append(node("p", "No claims on this page."));
    const list = node("ul");
    for (const claim of page.items) {
      const button = node("button", `${claim.anchor.claim_id} · ${status(claim.anchor)} · INR ${claim.requested_reimbursement}`);
      button.type = "button";
      button.setAttribute("aria-pressed", String(state.claim === claim.anchor.claim_id));
      button.addEventListener("click", () => { state.claim = claim.anchor.claim_id; refresh(); byId("current-title").focus(); });
      const item = node("li"); item.append(button, node("p", claim.message)); list.append(item);
    }
    panel.append(list);
    const previous = node("button", "Previous page"); previous.type = "button"; previous.disabled = !state.previous.length;
    previous.addEventListener("click", () => { state.offset = state.previous.pop(); state.claim = null; refresh(); byId("claims-title").focus(); });
    const next = node("button", "Next page"); next.type = "button"; next.disabled = page.next_offset === null;
    next.addEventListener("click", () => { state.previous.push(state.offset); state.offset = page.next_offset; state.claim = null; refresh(); byId("claims-title").focus(); });
    panel.append(previous, next);
  }
  function refresh() {
    gate.invalidate(); clear();
    if (!state.employee) return;
    const employee = encodeURIComponent(state.employee);
    read("claims", `${state.employee}:${state.offset}`, `/api/claims?employee_id=${employee}&limit=50&offset=${state.offset}`, renderClaims);
    if (state.claim) read("current", state.claim, `/api/claims/${encodeURIComponent(state.claim)}`, (panel, claim) => {
      renderCurrent(panel, claim);
      window.JevCommandUI?.setClaim(claim);
    });
    if (state.claim && window.JevHistory) {
      read("history", state.claim, `/api/claims/${encodeURIComponent(state.claim)}/history`, window.JevHistory.history);
      read("decision-details", state.claim, `/api/claims/${encodeURIComponent(state.claim)}/decision-details`, window.JevHistory.decisionDetails);
    }
    if (state.date) read("allowances", `${state.employee}:${state.date}`, `/api/allowances?employee_id=${employee}&invoice_date=${encodeURIComponent(state.date)}`, renderAllowances);
    else message(byId("allowances-body"), "Choose an invoice date to view allowances.");
  }
  function start() {
    window.JevCommandUI?.start(refresh);
    clear();
    byId("employee-form").addEventListener("submit", (event) => {
      event.preventDefault(); state.employee = byId("employee").value.trim(); state.claim = null; state.offset = 0; state.previous = []; refresh();
    });
    byId("employee").addEventListener("input", () => {
      state.employee = ""; state.claim = null; state.offset = 0; state.previous = []; gate.invalidate(); clear();
    });
    byId("invoice-date").addEventListener("input", () => { state.date = byId("invoice-date").value; refresh(); });
    byId("refresh").addEventListener("click", refresh);
  }
  return { start, renderCurrent, renderAllowances };
})();
window.JevUI.start();
