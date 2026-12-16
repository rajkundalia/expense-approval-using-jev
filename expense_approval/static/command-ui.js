"use strict";
window.JevCommandUI = (() => {
  const fields = ["employee_id", "merchant_name", "invoice_number", "invoice_date", "invoice_item_name", "invoice_item_amount", "reimbursement_category", "requested_reimbursement", "employee_justification", "invoice_line_number"];
  const revisionActions = ["ORDINARY_CORRECTION", "UNCERTAIN_ITEM_RESPONSE", "RELIABLE_ITEM_RESPONSE", "CATEGORY_RESPONSE", "SEMANTIC_RESPONSE"];
  const revisionLabels = { ORDINARY_CORRECTION: "Correct claim details", UNCERTAIN_ITEM_RESPONSE: "Clarify which item you purchased", RELIABLE_ITEM_RESPONSE: "Respond about the item", CATEGORY_RESPONSE: "Respond about the category", SEMANTIC_RESPONSE: "Answer the purpose question" };
  const byId = id => document.getElementById(id);
  let claim = null, mode = "initial", draftAnchor = null, resolutionBinding = null, manager, refreshReads;
  function text(tag, value) { const element = document.createElement(tag); if (value !== undefined) element.textContent = String(value); return element; }
  function notice(value) { byId("form-feedback").textContent = value; }
  function allowed(action) { return claim?.actions.some(item => item.action === action && item.available); }
  function draftMatches() {
    return claim && draftAnchor && ["claim_id", "revision_id", "evidence_version", "status", "state_version"].every(field => claim.anchor[field] === draftAnchor[field]);
  }
  function updateControls() {
    const state = manager.snapshot();
    const blocked = state.blocked || state.inFlight;
    byId("submit-evidence").disabled = blocked || (mode === "revision" && (!draftMatches() || !allowed(byId("revision-action").value)));
    byId("report-inability").disabled = blocked || !allowed("COMPONENT_INABILITY");
    byId("cancel-claim").disabled = blocked || !allowed("CANCELLATION");
    byId("retry-claim").disabled = blocked || !allowed("TECHNICAL_RETRY") || !claim?.technical_retry?.admission_operation_id;
    byId("edit-selected").disabled = !claim || claim.evidence_support !== "SUPPORTED" || !revisionActions.some(allowed);
    byId("resolves-inability").disabled = mode !== "revision" || !draftMatches() || !claim?.context.active_inability_operation_id;
    byId("resubmit-command").disabled = !state.slot || state.inFlight;
    byId("resubmit-command").textContent = state.slot?.phase === "settled" ? "Retry local retirement" : "Resubmit exact command";
    byId("forget-command").disabled = state.inFlight || (!state.blocked);
    byId("revision-controls").hidden = mode !== "revision";
    byId("revision-heading").hidden = mode !== "revision";
    byId("submit-evidence").textContent = mode === "initial" ? "Submit claim →" : "Submit revision →";
    byId("form-mode").textContent = mode === "initial" ? "New claim" : `Revision draft · ${!claim ? "Select and refresh this claim to confirm the draft target." : !draftMatches() ? "The claim changed or another claim is selected. Your draft is kept. Review and reload the current evidence before submitting." : "Draft matches the selected claim."}`;
    byId("revision-target").textContent = draftAnchor
      ? `Bound claim ${draftAnchor.claim_id} · Evidence version ${draftAnchor.evidence_version} · State version ${draftAnchor.state_version}`
      : "";
  }
  function setClaim(value) {
    if (!value || claim?.anchor.claim_id !== value.anchor.claim_id) byId("action-feedback").textContent = "";
    claim = value;
    if (!claim) { updateControls(); return; }
    const selected = byId("revision-action").value;
    const options = [text("option", "Choose an explicit revision action")]; options[0].value = "";
    for (const action of revisionActions) {
      if (!allowed(action) && selected !== action) continue;
      const option = text("option", allowed(action) ? revisionLabels[action] : `${revisionLabels[action]} (currently unavailable)`); option.value = action; option.disabled = !allowed(action); options.push(option);
    }
    byId("revision-action").replaceChildren(...options);
    byId("revision-action").value = selected;
    if (draftAnchor?.claim_id === claim.anchor.claim_id && byId("resolves-inability").checked && resolutionBinding !== claim.context.active_inability_operation_id) {
      byId("resolves-inability").checked = false; resolutionBinding = null;
      notice("The active inability report changed. Review it before making a new resolution assertion.");
    }
    updateControls();
  }
  function renderState(state) {
    const active = document.activeElement;
    const activeCommandControl = ["submit-evidence", "report-inability", "cancel-claim", "retry-claim", "resubmit-command", "forget-command"].includes(active?.id);
    byId("command-status").hidden = !state.blocked && !state.receipt;
    byId("command-status").setAttribute("data-blocked", String(state.blocked));
    byId("command-recovery").hidden = !state.blocked;
    byId("retained-command").hidden = !state.blocked;
    const panel = byId("retained-command"); panel.replaceChildren();
    if (state.slot) {
      const saved = text("details", undefined);
      saved.append(text("summary", "Saved request details"), text("p", `${state.slot.kind} · ${state.slot.endpoint} · ${state.slot.phase}`), text("p", state.slot.label));
      saved.append(text("p", `Operation: ${state.slot.operationId}. Navigation and input edits never replace this request.`));
      panel.append(saved);
    } else panel.append(text("p", "No unresolved command retained."));
    if (state.storageError) panel.append(text("p", state.storageError));
    if (state.receipt) renderReceipt(state.receipt);
    if (state.blocked) {
      byId("receipt-summary").textContent = state.inFlight ? "Submitting your request" : "Submission needs attention · new submissions paused";
      byId("receipt-label").textContent = state.slot?.uncertain && state.slot.phase === "uncertain" && !state.inFlight
        ? "We couldn’t confirm whether the request was saved. Retry only the original request." : state.slot?.label || state.storageError;
    }
    updateControls();
    if (activeCommandControl && active.disabled) {
      byId("command-status").hidden = false;
      byId("retained-command").hidden = false;
      byId("retained-command").focus();
    }
  }
  function receiptSummary(receipt) {
    const body = receipt.body || {}, progression = body.progression;
    if (receipt.label.startsWith("Historical replay")) return "Historical result returned - execution was not resumed";
    if (receipt.label.startsWith("Committed incomplete")) return "Evidence recorded - execution incomplete";
    const definitive = receipt.label.startsWith("Definitive command result") || receipt.label.startsWith("Definitive rejection");
    if (!definitive) return "Submission needs attention - inspect the recorded result";
    const outcome = progression?.recorded_outcome?.outcome || body.command_result?.outcome;
    const labels = { PROCESSABLE: "Claim eligible for processing - no payment made", POLICY_RESTRICTION: "Policy restriction recorded", NEED_INFO: "More information required", HUMAN_REVIEW: "Review required", CANCELLED: "Cancellation recorded", REFERRED: "Inability report recorded", ALREADY_REFERRED: "Inability report already recorded", INVALID: "Submitted evidence needs correction", DUPLICATE_CONFLICT: "Invoice-line conflict", STALE: "Claim changed - command not applied", NOT_EDITABLE: "Claim is not editable", ACTION_NOT_ALLOWED: "Action is not available", LIMIT_REACHED: "Response limit reached" };
    if (outcome === "ADMITTED") return "Evidence accepted - no completed decision in this receipt";
    return labels[outcome] || "Command result received - inspect the recorded outcome";
  }
  function renderReceipt(receipt) {
    byId("receipt-summary").textContent = receiptSummary(receipt);
    byId("receipt-label").textContent = `${receipt.kind} · HTTP ${receipt.status} · Submission receipt; current views are separate.`;
    const panel = byId("command-receipt"); panel.replaceChildren();
    panel.append(text("h3", "Last POST result"), text("p", `${receipt.kind} · ${receipt.endpoint} · HTTP ${receipt.status}`), text("p", receipt.label));
    const body = receipt.body && typeof receipt.body === "object" ? receipt.body : {};
    if (body.error) panel.append(text("p", `${body.error.code}: ${body.error.message}`));
    if (body.command_result) {
      const result = body.command_result;
      panel.append(text("p", `Command result (admission/action${body.replayed ? "; historical replay" : ""}): ${result.outcome} · ${result.reason_code}`));
      if (result.allowance_restriction_message) panel.append(text("p", result.allowance_restriction_message));
      const issues = Array.isArray(result.validation_issues) ? result.validation_issues : [];
      if (issues.length) panel.append(text("h4", "Submitted evidence issues"));
      for (const issue of issues) {
        const location = Array.isArray(issue?.location) ? JSON.stringify(issue.location) : "unavailable";
        panel.append(text("p", `Location ${location} · ${issue?.code} · ${issue?.message}`));
      }
    }
    if (body.progression) {
      panel.append(text("p", `Progression: ${body.progression.stop} · ${body.progression.reason_code}`));
      for (const stage of Array.isArray(body.progression.stages) ? body.progression.stages : []) panel.append(text("p", `${stage?.question_kind}: ${stage?.completion}; application ${stage?.application_outcome || "not recorded"}`));
      if (body.progression.recorded_outcome) panel.append(text("p", `Recorded progression outcome: ${body.progression.recorded_outcome.outcome} · ${body.progression.recorded_outcome.reason_code}`));
      if (body.progression.recorded_outcome?.allowance_restriction_message) panel.append(text("p", body.progression.recorded_outcome.allowance_restriction_message));
      if (body.progression.diagnostic_configuration_issue) panel.append(text("p", body.progression.diagnostic_configuration_issue.message));
    }
    // This snapshot belongs to the POST receipt, never to the selected current view.
    if (body.current_claim?.anchor) {
      panel.append(text("p", `Claim snapshot returned with POST (${body.current_claim.anchor.claim_id}): ${body.current_claim.anchor.status ?? "No completed decision recorded"}. Current views are refreshed separately.`));
      panel.append(text("p", body.current_claim.message));
      if (body.current_claim.benefits_team_guidance) panel.append(text("p", body.current_claim.benefits_team_guidance));
    }
  }
  function rawEvidence() {
    const raw = Object.fromEntries(fields.map(field => [field, byId(`claim-${field}`).value]));
    const line = raw.invoice_line_number;
    if (line === "") delete raw.invoice_line_number;
    else if (/^[1-9][0-9]*$/.test(line) && Number.isSafeInteger(Number(line))) raw.invoice_line_number = Number(line);
    return raw;
  }
  async function submit(kind) {
    const fromForm = kind === "initial" || kind === "revision";
    const feedback = byId(fromForm ? "form-feedback" : "action-feedback");
    feedback.textContent = "";
    try {
      if (manager.snapshot().blocked || manager.snapshot().inFlight) throw new Error("A retained command must be resolved or explicitly forgotten first.");
      if (kind === "revision" && !draftMatches()) throw new Error("The claim changed or its current anchor is unavailable. Entered evidence is preserved. Explicitly review and reload current evidence before submitting this revision.");
      if (kind === "revision" && byId("resolves-inability").checked && resolutionBinding !== claim.context.active_inability_operation_id) throw new Error("Review the current inability report before asserting resolution.");
      const spec = window.JevCommands.build(kind, { claim: kind === "revision" ? { ...claim, anchor: draftAnchor } : claim, raw: rawEvidence(), action: byId("revision-action").value, resolves: byId("resolves-inability").checked, inability: byId("inability-kind").value, reason: byId("cancellation-reason").value });
      if (fromForm) notice("The request is frozen before submission. Input changes affect only a later command.");
      await manager.submit(spec);
    } catch (error) { feedback.textContent = error.message; }
  }
  function start(refresh) {
    refreshReads = refresh;
    // Access to sessionStorage itself can throw; treat it like any read failure.
    const storage = { getItem(key) { return window.sessionStorage.getItem(key); }, setItem(key, value) { window.sessionStorage.setItem(key, value); }, removeItem(key) { window.sessionStorage.removeItem(key); } };
    manager = window.JevCommands.createManager({ storage, fetcher: (...args) => window.fetch(...args), uuid: () => window.crypto.randomUUID(), changed: renderState, received: () => refreshReads() });
    byId("claim-form").addEventListener("submit", event => { event.preventDefault(); submit(mode); });
    byId("new-claim").addEventListener("click", () => {
      mode = "initial"; draftAnchor = null; resolutionBinding = null; byId("resolves-inability").checked = false; notice("New-claim mode. Entered evidence is preserved; edit it for the new claim."); updateControls(); window.JevUI?.showView("new-claim");
    });
    byId("edit-selected").addEventListener("click", () => {
      if (!claim || byId("edit-selected").disabled) return;
      if (!window.confirm("Replace the form's entered evidence with the selected claim's current evidence? Any unsaved form edits will be replaced.")) return;
      for (const field of fields) byId(`claim-${field}`).value = claim.evidence[field] ?? "";
      mode = "revision"; draftAnchor = { ...claim.anchor }; resolutionBinding = null; byId("revision-action").value = ""; byId("resolves-inability").checked = false;
      notice("Choose an explicit action. Full revised evidence will be submitted; the server validates eligibility and counts."); updateControls(); window.JevUI?.showView("new-claim");
    });
    byId("revision-action").addEventListener("change", updateControls);
    byId("resolves-inability").addEventListener("change", () => { resolutionBinding = byId("resolves-inability").checked ? claim?.context.active_inability_operation_id : null; });
    byId("report-inability").addEventListener("click", () => submit("inability"));
    byId("cancel-claim").addEventListener("click", () => submit("cancellation"));
    byId("retry-claim").addEventListener("click", () => submit("retry"));
    byId("resubmit-command").addEventListener("click", () => manager.resubmit());
    byId("forget-command").addEventListener("click", () => {
      if (manager.snapshot().inFlight) return;
      if (window.confirm("Forget local tracking only? The request may already have persisted. Forgetting does not cancel or undo it; another command could duplicate work or conflict. Exact resubmission will no longer be available here.")) manager.forget();
    });
    byId("receipt-toggle").addEventListener("click", () => {
      const open = byId("receipt-details").hidden;
      byId("receipt-details").hidden = !open;
      byId("receipt-toggle").setAttribute("aria-expanded", String(open));
      byId("receipt-toggle").textContent = open ? "Hide submission details" : "View submission details";
    });
    renderState(manager.snapshot());
  }
  return { start, setClaim, receiptSummary };
})();
