"use strict";
window.JevHistory = (() => {
  const j4Disclaimer = "This score indicates how completely the clarification question was answered; it does not determine reimbursement eligibility or the final decision.";
  function node(tag, value) {
    const element = document.createElement(tag);
    if (value !== undefined) element.textContent = String(value);
    return element;
  }
  const label = key => key.replaceAll("_", " ");
  // Render only the public API projection. Keep type tags, nulls, order and
  // decimal strings intact; never decode SDK bodies or reinterpret findings.
  function valueView(value) {
    if (value === null) return node("span", "null");
    if (value === undefined) return node("span", "Not returned");
    if (Array.isArray(value)) {
      if (!value.length) return node("span", "None returned");
      const list = node("ol");
      for (const valueItem of value) { const item = node("li"); item.append(valueView(valueItem)); list.append(item); }
      return list;
    }
    if (typeof value === "object") return fields(value);
    return node("span", value);
  }
  function fields(record, exclude = []) {
    const list = node("dl");
    for (const [key, value] of Object.entries(record)) {
      if (exclude.includes(key)) continue;
      const entry = node("dd"); entry.append(valueView(value)); list.append(node("dt", label(key)), entry);
    }
    return list;
  }
  function distribution(probabilities, title) {
    const table = node("table"); table.append(node("caption", title));
    const head = node("thead"), row = node("tr");
    for (const name of ["Label", "Saved probability"]) { const cell = node("th", name); cell.scope = "col"; row.append(cell); }
    head.append(row); table.append(head);
    const body = node("tbody");
    for (const [name, probability] of Object.entries(probabilities)) { const item = node("tr"); item.append(node("td", name), node("td", probability)); body.append(item); }
    table.append(body); const wrap = node("div"); wrap.className = "table-wrap"; wrap.append(table); return wrap;
  }
  function record(title, data, excluded = []) {
    const item = node("details"); item.append(node("summary", title), fields(data, excluded)); return item;
  }
  function operation(data) {
    const item = record(`${data.occurred_at} · ${data.kind} · ${data.outcome ?? "No supported outcome"} · ${data.attribution ?? "Attribution unavailable"}`, data);
    return item;
  }
  function evaluation(data) {
    const item = record(`${data.started_at} · ${data.question_kind} · ${data.completion} · ${data.attribution ?? "Attribution unavailable"}`, data, ["choice"]);
    if (data.choice) {
      const saved = node("div"); saved.append(node("h4", "Saved Choice interpretation"), fields(data.choice, ["probabilities"]), distribution(data.choice.probabilities, `${data.question_kind} complete saved distribution`)); item.append(saved);
    } else item.append(node("p", "No saved Choice interpretation returned. Choice applies to J1/J2; J3/J4 findings are presented separately below."));
    return item;
  }
  function diagnostic(data) {
    const item = record(`${data.question_kind} · ${data.display_status} · ${data.attribution ?? "Attribution unavailable"}`, data, ["probability", "score", "confidence", "probabilities", "disclaimer"]);
    if (data.question_kind === "J3") {
      item.append(node("h4", "J3 advisory semantic-support probability"), valueView(data.probability), node("p", "Probability concerns semantic support in the bound evidence. It is not the probability that the claim decision is correct; it does not determine eligibility."));
    } else {
      item.append(node("h4", "J4 informational clarification-resolution score"), fields({ score: data.score, confidence: data.confidence }));
      if (data.probabilities) item.append(distribution(data.probabilities, "J4 complete saved rubric probabilities"));
      item.append(node("p", data.disclaimer ?? j4Disclaimer));
    }
    return item;
  }
  function collection(panel, title, items, render) {
    const section = node("div"); section.className = "history-group"; section.append(node("h3", title));
    if (!items.length) section.append(node("p", "No records returned."));
    for (const item of items) section.append(render(item));
    panel.append(section);
  }
  function diagnostics(panel, items) {
    panel.append(node("p", "Diagnostics are independent observations; they never override the critical decision. ABSENT is not queued work. INCOMPLETE does not promise background completion. Stored disposition and current/historical attribution are separate."));
    collection(panel, "J3 / J4 diagnostic attempts and findings", items, diagnostic);
  }
  function identity(panel, data) {
    panel.append(fields({ claim_id: data.claim_id, current_anchor: data.current_anchor }), node("p", "Each collection retains API order and version attribution. Separate GET panels are separate snapshots. Refresh reads to observe later changes."));
  }
  function history(panel, data) {
    panel.replaceChildren(); identity(panel, data);
    collection(panel, "Submitted revisions · accepted and failed", data.revisions, revision => record(`${revision.submitted_at} · ${revision.action} · ${revision.disposition} · evidence ${revision.evidence_version ?? "not accepted"}`, revision));
    collection(panel, "Employee, application and finalization operations", data.operations, operation);
    collection(panel, "Lifecycle events", data.events, event => record(`${event.occurred_at} · ${event.kind}`, event));
    panel.append(node("p", "Capture, application and finalization completion are independent. A captured evaluation or saved HANDOFF is not a completed claim decision."));
    collection(panel, "All evaluation execution records", data.evaluations, evaluation);
    diagnostics(panel, data.diagnostics);
  }
  function authority(panel, title, data, unavailable) {
    panel.append(node("h3", title));
    if (data) panel.append(operation(data)); else panel.append(node("p", unavailable));
  }
  function decisionDetails(panel, data) {
    panel.replaceChildren(); identity(panel, data);
    panel.append(node("p", data.message));
    if (data.benefits_team_guidance) panel.append(node("p", data.benefits_team_guidance));
    panel.append(fields({ current_reason_code: data.current_reason_code, current_state_support: data.current_state_support, current_state_event_id: data.current_state_event_id }));
    authority(panel, "Current state producer · server-projected authority", data.current_state_producer, "No supported current state producer returned.");
    authority(panel, "Current decision · server-projected authority", data.current_decision, "No current decision projected. Historical favorable interpretations do not establish a current decision.");
    authority(panel, "Retained semantic reference · separate from current decision", data.retained_semantic_reference, "No retained semantic reference returned.");
    panel.append(node("p", "Saved thresholds, margins and reliability are shown exactly as recorded. Historical findings are not reassessed with current settings. PROCESSABLE means eligible for processing, not paid."));
    collection(panel, "Operation records", data.operations, operation);
    collection(panel, "All evaluation execution records · saved J1/J2 interpretations", data.evaluations, evaluation);
    diagnostics(panel, data.diagnostics);
  }
  return { history, decisionDetails };
})();
