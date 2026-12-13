"use strict";
window.JevCommandUI = (() => {
  const fields = ["employee_id", "merchant_name", "invoice_number", "invoice_date", "invoice_item_name", "invoice_item_amount", "reimbursement_category", "requested_reimbursement", "employee_justification", "invoice_line_number"];
  const revisionActions = ["ORDINARY_CORRECTION", "UNCERTAIN_ITEM_RESPONSE", "RELIABLE_ITEM_RESPONSE", "CATEGORY_RESPONSE", "SEMANTIC_RESPONSE"];
  const byId = id => document.getElementById(id);
  let claim = null, mode = "initial", draftAnchor = null, resolutionBinding = null, manager, refreshReads;
  function text(tag, value) { const element = document.createElement(tag); element.textContent = String(value); return element; }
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
    byId("form-mode").textContent = mode === "initial" ? "New claim" : `Revision draft for ${draftAnchor.claim_id} · evidence ${draftAnchor.evidence_version} · state ${draftAnchor.state_version}. ${!claim ? "Select and refresh this claim to check the draft binding." : !draftMatches() ? "The claim changed or another claim is selected. Entered evidence is preserved; explicitly review and reload current evidence before submitting." : "Current anchor matches the explicitly loaded evidence."}`;
  }
  function setClaim(value) {
    claim = value;
    if (!claim) { updateControls(); return; }
    const selected = byId("revision-action").value;
    const options = [text("option", "Choose an explicit revision action")]; options[0].value = "";
    for (const action of revisionActions) {
      if (!allowed(action) && selected !== action) continue;
      const option = text("option", allowed(action) ? action : `${action} (currently unavailable)`); option.value = action; option.disabled = !allowed(action); options.push(option);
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
    const panel = byId("retained-command"); panel.replaceChildren();
    if (state.slot) {
      panel.append(text("p", `${state.slot.kind} · ${state.slot.endpoint} · ${state.slot.phase}`), text("p", state.slot.label));
      panel.append(text("p", `Operation: ${state.slot.operationId}. Navigation and input edits never replace this request.`));
    } else panel.append(text("p", "No unresolved command retained."));
    if (state.storageError) panel.append(text("p", state.storageError));
    if (state.receipt) renderReceipt(state.receipt);
    updateControls();
    if (activeCommandControl && active.disabled) byId("retained-command").focus();
  }
  function renderReceipt(receipt) {
    const panel = byId("command-receipt"); panel.replaceChildren();
    panel.append(text("h3", "Last POST result"), text("p", `${receipt.kind} · ${receipt.endpoint} · HTTP ${receipt.status}`), text("p", receipt.label));
    const body = receipt.body && typeof receipt.body === "object" ? receipt.body : {};
    if (body.error) panel.append(text("p", `${body.error.code}: ${body.error.message}`));
    if (body.command_result) {
      const result = body.command_result;
      panel.append(text("p", `Command result (admission/action${body.replayed ? "; historical replay" : ""}): ${result.outcome} · ${result.reason_code}`));
      if (result.allowance_restriction_message) panel.append(text("p", result.allowance_restriction_message));
      for (const issue of Array.isArray(result.validation_issues) ? result.validation_issues : []) panel.append(text("p", `${Array.isArray(issue?.location) ? issue.location.join(".") : "Validation"}: ${issue?.message} (${issue?.code})`));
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
    try {
      if (manager.snapshot().blocked || manager.snapshot().inFlight) throw new Error("A retained command must be resolved or explicitly forgotten first.");
      if (kind === "revision" && !draftMatches()) throw new Error("The claim changed or its current anchor is unavailable. Entered evidence is preserved. Explicitly review and reload current evidence before submitting this revision.");
      if (kind === "revision" && byId("resolves-inability").checked && resolutionBinding !== claim.context.active_inability_operation_id) throw new Error("Review the current inability report before asserting resolution.");
      const spec = window.JevCommands.build(kind, { claim: kind === "revision" ? { ...claim, anchor: draftAnchor } : claim, raw: rawEvidence(), action: byId("revision-action").value, resolves: byId("resolves-inability").checked, inability: byId("inability-kind").value, reason: byId("cancellation-reason").value });
      notice("The request is frozen before submission. Input changes affect only a later command.");
      await manager.submit(spec);
    } catch (error) { notice(error.message); }
  }
  function start(refresh) {
    refreshReads = refresh;
    // Access to sessionStorage itself can throw; treat it like any read failure.
    const storage = { getItem(key) { return window.sessionStorage.getItem(key); }, setItem(key, value) { window.sessionStorage.setItem(key, value); }, removeItem(key) { window.sessionStorage.removeItem(key); } };
    manager = window.JevCommands.createManager({ storage, fetcher: (...args) => window.fetch(...args), uuid: () => window.crypto.randomUUID(), changed: renderState, received: () => refreshReads() });
    byId("claim-form").addEventListener("submit", event => { event.preventDefault(); submit(mode); });
    byId("new-claim").addEventListener("click", () => {
      mode = "initial"; draftAnchor = null; resolutionBinding = null; byId("resolves-inability").checked = false; notice("New-claim mode. Entered evidence is preserved; edit it for the new claim."); updateControls();
    });
    byId("edit-selected").addEventListener("click", () => {
      if (!claim || byId("edit-selected").disabled) return;
      if (!window.confirm("Replace the form's entered evidence with the selected claim's current evidence? Any unsaved form edits will be replaced.")) return;
      for (const field of fields) byId(`claim-${field}`).value = claim.evidence[field] ?? "";
      mode = "revision"; draftAnchor = { ...claim.anchor }; resolutionBinding = null; byId("revision-action").value = ""; byId("resolves-inability").checked = false;
      notice("Choose an explicit action. Full revised evidence will be submitted; the server validates eligibility and counts."); updateControls();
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
    renderState(manager.snapshot());
  }
  return { start, setClaim };
})();
