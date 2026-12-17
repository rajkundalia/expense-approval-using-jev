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
  const explorerTitles = { J1: "Category check", J2: "Purpose check", J3: "Policy support", J4: "Clarification answer" };
  const percentFormat = new Intl.NumberFormat("en", { style: "percent", maximumFractionDigits: 1 });
  const answerLevels = ["Didn’t address the question", "Partly answered", "Fully answered"];
  const attribution = { CURRENT: "Current state", HISTORICAL_STATE: "Historical state", HISTORICAL_EVIDENCE: "Historical evidence" };
  const completion = { CAPTURED: "Saved interpretation", FINDING: "Finding recorded", ABSENT: "No assessment recorded", INCOMPLETE: "Execution incomplete", FAILURE: "Check failed", UNSUPPORTED: "Unsupported evidence" };
  const choiceLabels = { SUPPORTED: "Supported", UNRELATED: "Unrelated", UNCLEAR: "Unclear", INCONSISTENT: "Inconsistent", INSUFFICIENT_INFORMATION: "Insufficient information", MIXED_ITEMS: "Mixed items", OTHER: "Other" };
  function savedLabel(key) { return choiceLabels[key] ?? window.JevUI?.category(key) ?? key; }
  function assessmentHeader(panel, kind, subtitle, heading = questions[kind] ?? kind) {
    const header = node("header", undefined, "assessment-header");
    const title = node("div");
    title.append(node("h3", heading));
    if (subtitle) title.append(node("p", subtitle, "supporting"));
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
  function distribution(probabilities, title, { displayLabel = name => name, displayProbability = value => value } = {}) {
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
      item.append(node("td", displayLabel(name)), visual, node("td", displayProbability(probability), "numeric")); body.append(item);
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
  function evaluation(data, explorerLabel, feedback) {
    const compact = explorerLabel !== undefined;
    const item = compact ? node("li") : node("article", undefined, "assessment-card");
    const kind = data.question_kind;
    if (compact) item.append(node("p", explorerLabel, "assessment-meta"));
    else assessmentHeader(item, kind, `${completion[data.completion] ?? data.completion ?? "Completion unavailable"} · ${attribution[data.attribution] ?? "Attribution unavailable"}`);
    const choice = data.choice;
    const details = node("details");
    details.append(node("summary", compact ? "Technical details" : `${kind} evidence & provenance`));
    if (!choice) item.append(node("p", compact ? "No result recorded." : "No saved interpretation returned.", "assessment-finding"));
    else {
      const result = node("div", undefined, "assessment-result");
      const finding = kind === "J2" && choice.chosen_label === "SUPPORTED" ? "Purpose supported" : savedLabel(choice.chosen_label);
      result.append(node("p", finding, "assessment-finding"));
      if (!compact) result.append(node("span", choice.reliable === true ? "Reliable" : choice.reliable === false ? "Not reliable" : "Reliability unavailable", "status-pill"));
      else if (feedback?.passed) result.append(node("span", "Passed", "check-passed-badge"));
      else if (choice.reliable === false) result.append(node("span", "Below the confidence checks", "supporting"));
      item.append(result);
      if (feedback?.message) item.append(node("p", feedback.message, "supporting"));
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
      const metricsHost = compact ? details : item;
      metricsHost.append(metrics);
      if (choice.probabilities) metricsHost.append(distribution(choice.probabilities, "Saved probability distribution", { displayLabel: savedLabel }));
    }
    if (compact) details.append(record(`${kind} evidence & provenance`, data));
    else details.append(fields(data));
    details.append(rawRecord(data)); item.append(details);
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
  function decisionRecord(data, title = "Decision record & provenance") {
    const technical = node("details");
    technical.append(node("summary", title));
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
  function decisionSummary(panel, data, showRecord = true) {
    const card = node("section", undefined, "decision-banner");
    const summary = node("div");
    const anchor = data.current_anchor;
    const outcome = !data.current_decision && anchor?.status != null ? "No supported current decision returned" : window.JevUI?.status(anchor) ?? anchor?.status ?? "No completed decision recorded";
    const explanation = data.current_decision && anchor?.status === "PROCESSABLE" && data.current_reason_code === "FINAL_CHECKS_PASSED"
      ? window.JevUI?.paymentMessage ?? data.message : data.message;
    summary.append(node("p", "Current claim decision", "supporting"), node("h2", outcome), node("p", explanation));
    const change = clarificationChange(data);
    if (change) {
      const after = node("div", undefined, "clarification-change");
      after.append(node("h3", "What changed after you answered"), node("p", change));
      summary.append(after);
    }
    if (data.benefits_team_guidance) summary.append(node("p", data.benefits_team_guidance, "notice"));
    card.append(summary);
    if (showRecord) card.append(decisionRecord(data));
    panel.replaceChildren(card);
  }
  function decisionPreview(panel, claim) {
    const card = node("section", undefined, "decision-banner");
    const summary = node("div");
    summary.append(node("p", "Current claim status", "supporting"), node("h2", window.JevUI.status(claim.anchor)),
      node("p", claim.anchor.status === "PROCESSABLE" ? window.JevUI.paymentMessage : claim.message));
    card.append(summary);
    panel.replaceChildren(card, node("p", "Loading check details…", "supporting"));
  }
  function savedCheckFeedback(item, data) {
    const category = item.question_kind === "J1";
    const kind = category ? "J1_OUTCOME_APPLICATION_RECORDED" : "J2_OUTCOME_APPLICATION_RECORDED";
    const application = data.operations.find(operation => operation.kind === kind
      && operation.support === "SUPPORTED" && operation.evaluation_id === item.evaluation_id);
    const passed = application?.outcome === "HANDOFF"
      && application.reason_code === (category ? "J1_MATCHING_COVERED_CATEGORY" : "J2_SUPPORTED");
    if (!passed) return { message: application?.outcome === "APPLIED" && application.after?.status === "NEED_INFO" ? "More information was requested." : "" };
    const decision = data.current_decision;
    const used = decision && (category ? decision.selected_j1_evaluation_id : decision.j2_evaluation_id) === item.evaluation_id;
    const message = category ? "Matched the selected category." : "The stated purpose met the policy requirements.";
    return { passed, used, message: used ? `${message} Used in the current decision.` : message };
  }
  function clarificationChange(data) {
    const decision = data.current_decision;
    const purpose = decision?.j2_evaluation_id && data.evaluations.find(item => item.question_kind === "J2" && item.evaluation_id === decision.j2_evaluation_id);
    const input = purpose?.input_anchor;
    if (!input?.revision_id) return "";
    const linkedAnswer = data.diagnostics.some(item => {
      const accepted = item.provenance?.accepted_anchor;
      return item.question_kind === "J4" && item.support === "SUPPORTED" && accepted
        && ["claim_id", "revision_id", "evidence_version"].every(field => accepted[field] === input[field]);
    });
    if (!linkedAnswer) return "";
    const purposePassed = savedCheckFeedback(purpose, data).passed;
    if (purposePassed) {
      const category = data.evaluations.find(item => item.question_kind === "J1" && item.evaluation_id === decision.selected_j1_evaluation_id);
      const matched = category?.choice && savedCheckFeedback(category, data).passed
        ? `The category check matched ${savedLabel(category.choice.chosen_label)}. ` : "";
      const next = data.current_anchor?.status === "PROCESSABLE" ? " No further action is needed." : "";
      return `${matched}We asked for more information about the purpose. After you answered, the purpose check passed.${next}`;
    }
    const status = data.current_anchor?.status;
    if (status === "NEED_INFO") return "Your answer was saved. The purpose check asks for more information.";
    if (status === "HUMAN_REVIEW") return "Your answer was saved. The claim needs review.";
    if (decision.reason_code === "J2_UNRELATED") return "After you answered, the purpose check found that the expense falls outside the policy.";
    return "Your answer was saved and the purpose was checked again.";
  }
  function explorerCheck(kind, items, data) {
    const card = node("article", undefined, "assessment-card explorer-card");
    assessmentHeader(card, kind, "", explorerTitles[kind]);
    if (!items.length) {
      card.append(node("p", "No check recorded.", "supporting"));
      return card;
    }
    const checks = node("ol", undefined, "check-list");
    for (const [index, item] of items.entries()) {
      const feedback = savedCheckFeedback(item, data);
      const row = evaluation(item, `Check ${index + 1}`, feedback);
      if (feedback.used) row.className = "check-used";
      checks.append(row);
    }
    card.append(checks);
    return card;
  }
  function mostLikelyRating(probabilities) {
    const weights = answerLevels.map((_, level) => Number(probabilities?.[level]));
    const highest = Math.max(...weights);
    const highestLevels = answerLevels.filter((_, level) => weights[level] === highest);
    return highestLevels.length === 1 ? highestLevels[0] : null;
  }
  function explorerDiagnostic(kind, items) {
    const advisory = kind === "J3";
    const card = node("article", undefined, `assessment-card explorer-card ${advisory ? "advisory" : "informational"}`);
    assessmentHeader(card, kind, "", explorerTitles[kind]);
    if (advisory) card.append(node("p", "How strongly the claim details support the policy.", "supporting"));
    if (!items.length) card.append(node("p", `No ${kind} assessment recorded`, "assessment-finding"));
    const technical = node("details", undefined, "explorer-technical");
    technical.append(node("summary", "Technical details"));
    // The API lists saved runs first, then projections for checks without an execution record.
    let number = 0;
    for (const item of items) {
      const row = node("div", undefined, "explorer-diagnostic");
      const checkLabel = item.evaluation_id ? `Check ${++number}` : "No check run";
      const result = advisory ? item.probability : item.score;
      const rating = !advisory && result != null ? mostLikelyRating(item.probabilities) : null;
      let finding = completion[item.completion] ?? "Result unavailable";
      if (result != null) {
        finding = advisory ? `${percentFormat.format(Number(result))} policy support`
          : rating ? `${rating} · ${result} out of 2` : `${result} out of 2 for answer completeness`;
      }
      const overview = node("div", undefined, "diagnostic-overview");
      const summary = node("div");
      summary.append(node("p", advisory && item.attribution === "CURRENT" ? `${checkLabel} · Current claim details` : checkLabel, "assessment-meta"),
        node("p", finding, "assessment-finding"));
      overview.append(summary);
      if (!advisory && item.probabilities) {
        const rubric = distribution(item.probabilities, "Answer ratings", {
          displayLabel: level => `${level} · ${answerLevels[level]}`,
          displayProbability: probability => percentFormat.format(Number(probability)),
        });
        rubric.className = "table-wrap rubric-snapshot";
        overview.append(rubric);
      }
      row.append(overview);
      if (!advisory && item.provenance?.question_text && item.evidence?.employee_justification) {
        const answer = node("details");
        answer.append(node("summary", "Question and answer"));
        const exchange = node("dl", undefined, "clarification-exchange");
        exchange.append(node("dt", "Clarification question"), node("dd", item.provenance.question_text),
          node("dt", "Employee’s answer"), node("dd", item.evidence.employee_justification));
        answer.append(exchange);
        if (result != null) answer.append(node("p", "No written feedback was recorded.", "supporting"));
        row.append(answer);
      }
      if (items.length > 1) technical.append(node("h4", checkLabel));
      technical.append(fields(item));
      if (!advisory && item.probabilities) technical.append(distribution(item.probabilities, "J4 complete saved rubric probabilities"));
      technical.append(rawRecord(item));
      card.append(row);
    }
    if (items.length) card.append(technical);
    if (!advisory && !items.length) card.append(node("p", "J4 runs after an answer to a purpose clarification is accepted.", "supporting"));
    return card;
  }
  function decisionDetails(panel, data) {
    decisionSummary(panel, data, false);
    const checks = node("div", undefined, "explorer-grid");
    const diagnostics = node("div", undefined, "explorer-grid");
    // The API provides check order. Keep each assessment type in its own group.
    for (const kind of ["J1", "J2"]) checks.append(explorerCheck(kind, data.evaluations.filter(item => item.question_kind === kind), data));
    for (const kind of ["J3", "J4"]) diagnostics.append(explorerDiagnostic(kind, data.diagnostics.filter(item => item.question_kind === kind)));
    panel.append(node("h2", "Claim checks", "explorer-heading"), checks,
      node("h2", "Additional assessments", "explorer-heading"), diagnostics,
      node("p", "J3 and J4 do not change the claim decision.", "explorer-note"),
      decisionRecord(data, "Full decision record"));
  }
  return { history, decisionDetails, decisionSummary, decisionPreview };
})();
