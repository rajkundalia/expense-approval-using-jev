"use strict";
window.JevHistory = (() => {
  const j4Disclaimer = "This score indicates how completely the clarification question was answered; it does not determine reimbursement eligibility or the final decision.";
  function node(tag, value, className) {
    const element = document.createElement(tag);
    if (value !== undefined) element.textContent = String(value);
    if (className) element.className = className;
    return element;
  }
  const label = key => key.replaceAll("_", " ");
  const questions = {
    J1: "Does the item match the category?",
    J2: "Does the purpose fit?",
    J3: "How much semantic support was recorded?",
    J4: "How fully was a clarification answered?",
  };
  const attribution = { CURRENT: "Current state", HISTORICAL_STATE: "Historical state", HISTORICAL_EVIDENCE: "Historical evidence" };
  const completion = { CAPTURED: "Saved interpretation", FINDING: "Finding recorded", ABSENT: "No assessment recorded", INCOMPLETE: "Execution incomplete", FAILURE: "Check failed", UNSUPPORTED: "Unsupported evidence" };
  const choiceLabels = { SUPPORTED: "Supported", UNRELATED: "Unrelated", UNCLEAR: "Unclear", INCONSISTENT: "Inconsistent", INSUFFICIENT_INFORMATION: "Insufficient information", MIXED_ITEMS: "Mixed items", OTHER: "Other" };
  function savedLabel(key) { return choiceLabels[key] ?? window.JevUI?.category(key) ?? key; }
  function assessmentHeader(panel, kind, subtitle) {
    const header = node("header", undefined, "assessment-header");
    const title = node("div");
    title.append(node("h3", questions[kind] ?? kind), node("p", subtitle, "supporting"));
    header.append(node("span", kind, "assessment-kind"), title);
    panel.append(header);
  }
  function rawRecord(record) {
    const raw = node("details", undefined, "raw-record");
    raw.append(node("summary", "Raw JSON"), node("pre", JSON.stringify(record, null, 2)));
    return raw;
  }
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
  function distribution(probabilities, title, friendly = false) {
    const table = node("table"); table.append(node("caption", title));
    const head = node("thead"), row = node("tr");
    for (const name of ["Label", "Distribution", "Saved probability"]) { const cell = node("th", name); cell.scope = "col"; row.append(cell); }
    head.append(row); table.append(head);
    const body = node("tbody");
    for (const [name, probability] of Object.entries(probabilities)) {
      const item = node("tr"), visual = node("td"); visual.className = "probability";
      // Browser meter parsing is purely visual. Exact strings remain in the table.
      // Never use these visual values to reassess reliability or calculate money.
      if (typeof probability === "string" && /^(?:0(?:\.\d+)?|1(?:\.0+)?)$/.test(probability)) {
        const meter = node("meter"); meter.setAttribute("min", "0"); meter.setAttribute("max", "1"); meter.setAttribute("value", probability); meter.setAttribute("aria-hidden", "true"); visual.append(meter);
      } else visual.append(node("span", "Visual unavailable"));
      item.append(node("td", friendly ? savedLabel(name) : name), visual, node("td", probability, "numeric")); body.append(item);
    }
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
    const item = node("article", undefined, "assessment-card");
    const kind = data.question_kind;
    assessmentHeader(item, kind, `${completion[data.completion] ?? data.completion ?? "Completion unavailable"} · ${attribution[data.attribution] ?? "Attribution unavailable"}`);
    const choice = data.choice;
    if (!choice) item.append(node("p", "No saved interpretation returned.", "assessment-finding"));
    else {
      const result = node("div", undefined, "assessment-result");
      const finding = kind === "J2" && choice.chosen_label === "SUPPORTED" ? "Purpose supported" : savedLabel(choice.chosen_label);
      result.append(node("p", finding, "assessment-finding"), node("span", choice.reliable === true ? "Reliable" : choice.reliable === false ? "Not reliable" : "Reliability unavailable", "status-pill"));
      item.append(result);
      const pass = value => value === true ? " · Pass" : value === false ? " · Below threshold" : "";
      const metrics = node("dl", undefined, "assessment-metrics");
      for (const [key, value] of [
        ["Confidence", `${choice.confidence ?? "Unavailable"}${pass(choice.confidence_passes)}`],
        ["Probability margin", `${choice.margin ?? "Unavailable"}${pass(choice.margin_passes)}`],
        ["Min. confidence", choice.min_confidence ?? "Unavailable"],
        ["Min. margin", choice.min_probability_margin ?? "Unavailable"],
      ]) {
        const metric = node("div"); metric.append(node("dt", key), node("dd", value)); metrics.append(metric);
      }
      item.append(metrics);
      if (choice.probabilities) item.append(distribution(choice.probabilities, "Saved probability distribution", true));
    }
    const provenance = record(`${kind} evidence & provenance`, data);
    provenance.append(rawRecord(data)); item.append(provenance);
    return item;
  }
  function diagnostic(data) {
    const item = node("article", undefined, `assessment-card diagnostic-card ${data.question_kind === "J3" ? "advisory" : "informational"}`);
    const role = data.question_kind === "J3" ? "Advisory diagnostic" : "Informational diagnostic";
    assessmentHeader(item, data.question_kind, `${role} · ${attribution[data.attribution] ?? "Attribution unavailable"}`);
    const display = completion[data.display_status] ?? data.display_status ?? completion[data.completion];
    if (data.display_status !== "FINDING" && display) item.append(node("p", display, "assessment-meta"));
    const provenance = record(`${data.question_kind} evidence & provenance`, data);
    provenance.append(rawRecord(data));
    if (data.question_kind === "J3") {
      const result = node("div", undefined, "assessment-result");
      result.append(node("p", data.probability ?? "Unavailable", "diagnostic-number"), node("p", "Advisory semantic support probability"));
      item.append(result, node("p", "The probability concerns semantic support for the bound evidence. It is not the probability that the claim decision is correct and does not determine eligibility."));
    } else {
      item.append(node("p", "Clarification completeness", "assessment-finding"), fields({ score: data.score, confidence: data.confidence }));
      if (data.probabilities) item.append(distribution(data.probabilities, "J4 complete saved rubric probabilities"));
      item.append(node("p", data.disclaimer ?? j4Disclaimer));
    }
    if (data.completion === "INCOMPLETE") item.append(node("p", "No automatic background completion is promised."));
    if (data.completion === "ABSENT") item.append(node("p", "Absence does not indicate queued work."));
    item.append(provenance); return item;
  }
  function collection(panel, title, items, render) {
    const section = node("div"); section.className = "history-group"; section.append(node("h3", title));
    if (!items.length) section.append(node("p", "No records returned."));
    const collectionBody = node("div");
    collectionBody.className = title.includes("evaluation") || title.includes("diagnostic") ? "assessment-grid" : title === "Lifecycle events" ? "event-timeline" : "record-collection";
    for (const item of items) collectionBody.append(render(item));
    section.append(collectionBody);
    panel.append(section);
  }
  function diagnostics(panel, items) {
    panel.append(node("p", "Diagnostics are independent observations; they never override the critical decision. ABSENT is not queued work. INCOMPLETE does not promise background completion. Stored disposition and current/historical attribution are separate."));
    collection(panel, "J3 / J4 diagnostic attempts and findings", items, diagnostic);
    for (const kind of ["J3", "J4"]) if (!items.some(item => item.question_kind === kind)) panel.append(node("p", `No ${kind} assessment recorded. Absence does not indicate queued work.`));
  }
  function identity(panel, data) {
    panel.append(fields({ claim_id: data.claim_id, current_anchor: data.current_anchor }), node("p", "Each collection retains API order and version attribution. Separate GET panels are separate snapshots. Refresh reads to observe later changes."));
  }
  function history(panel, data) {
    panel.replaceChildren();
    const events = { INITIAL_CLAIM_STORED: "Initial claim stored", INITIAL_CLAIM_ADMITTED: "Claim admitted", J1_OUTCOME_APPLICATION_RECORDED: "Category result applied", J2_OUTCOME_APPLICATION_RECORDED: "Purpose result applied", FINAL_PROCESSING_RECORDED: "Final processing recorded" };
    collection(panel, "Lifecycle events", data.events, event => {
      const entry = record(events[event.kind] ?? label(event.kind), event);
      entry.children[0].append(node("span", event.occurred_at, "assessment-meta"));
      return entry;
    });
    const audit = node("details"); audit.append(node("summary", "Complete revisions, operations, evaluations and diagnostics"));
    identity(audit, data);
    collection(audit, "Submitted revisions / accepted and failed", data.revisions, revision => record(`${revision.submitted_at} / ${revision.action} / ${revision.disposition} / evidence ${revision.evidence_version ?? "not accepted"}`, revision));
    collection(audit, "Employee, application and finalization operations", data.operations, operation);
    audit.append(node("p", "Capture, application and finalization completion are independent. A captured evaluation or saved HANDOFF is not a completed claim decision."));
    collection(audit, "All evaluation execution records", data.evaluations, evaluation);
    diagnostics(audit, data.diagnostics);
    audit.append(rawRecord(data)); panel.append(audit);
  }
  function authority(panel, title, data, unavailable) {
    panel.append(node("h3", title));
    if (data) panel.append(operation(data)); else panel.append(node("p", unavailable));
  }
  function decisionRecord(data) {
    const technical = node("details");
    technical.append(node("summary", "Decision record & provenance"));
    identity(technical, data);
    technical.append(fields({ current_reason_code: data.current_reason_code, current_state_support: data.current_state_support, current_state_event_id: data.current_state_event_id }));
    authority(technical, "Current state producer", data.current_state_producer, "No supported current state producer returned.");
    authority(technical, "Current decision", data.current_decision, "No current decision projected. Historical favorable interpretations do not establish a current decision.");
    authority(technical, "Retained semantic reference", data.retained_semantic_reference, "No retained semantic reference returned.");
    collection(technical, "Operation records", data.operations, operation);
    collection(technical, "All evaluation execution records", data.evaluations, item => record(`${item.started_at} / ${item.question_kind} / ${item.completion} / ${item.attribution ?? "Attribution unavailable"}`, item));
    technical.append(rawRecord(data));
    return technical;
  }
  function decisionSummary(panel, data) {
    const card = node("section", undefined, "decision-banner");
    const summary = node("div");
    const anchor = data.current_anchor;
    const outcome = !data.current_decision && anchor?.status != null ? "No supported current decision returned" : window.JevUI?.status(anchor) ?? anchor?.status ?? "No completed decision recorded";
    const explanation = data.current_decision && anchor?.status === "PROCESSABLE" && data.current_reason_code === "FINAL_CHECKS_PASSED"
      ? "Final checks passed. No payment made." : data.message;
    summary.append(node("p", "Current claim decision", "supporting"), node("h2", outcome), node("p", explanation));
    if (data.benefits_team_guidance) summary.append(node("p", data.benefits_team_guidance, "notice"));
    card.append(summary, decisionRecord(data)); panel.replaceChildren(card);
  }
  function decisionDetails(panel, data) {
    decisionSummary(panel, data);
    const cards = node("div", undefined, "assessment-grid");
    // These are two independent collections, not an inferred cross-collection timeline.
    for (const item of data.evaluations) if (["J1", "J2"].includes(item.question_kind)) cards.append(evaluation(item));
    for (const item of data.diagnostics) cards.append(diagnostic(item));
    for (const kind of ["J1", "J2", "J3", "J4"]) {
      const source = ["J1", "J2"].includes(kind) ? data.evaluations : data.diagnostics;
      if (!source.some(item => item.question_kind === kind)) {
        const missing = node("article", undefined, `assessment-card ${kind === "J4" ? "informational" : kind === "J3" ? "advisory" : ""}`);
        assessmentHeader(missing, kind, kind === "J4" ? "Informational diagnostic" : kind === "J3" ? "Advisory diagnostic" : "Saved interpretation");
        missing.append(node("p", `No ${kind} assessment recorded`, "assessment-finding"), node("p", "Absence does not indicate queued work."));
        cards.append(missing);
      }
    }
    panel.append(cards, node("p", "Diagnostics are independent observations; they never override the critical decision. ABSENT is not queued work. INCOMPLETE does not promise background completion. Stored disposition and current/historical attribution are separate."));
  }
  return { history, decisionDetails, decisionSummary };
})();
