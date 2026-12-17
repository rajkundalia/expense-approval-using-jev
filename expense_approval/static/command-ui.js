"use strict";
window.JevCommandUI = (() => {
  const fields = ["employee_id", "merchant_name", "invoice_number", "invoice_date", "invoice_item_name", "invoice_item_amount", "reimbursement_category", "requested_reimbursement", "employee_justification", "invoice_line_number"];
  const revisionActions = ["ORDINARY_CORRECTION", "UNCERTAIN_ITEM_RESPONSE", "RELIABLE_ITEM_RESPONSE", "CATEGORY_RESPONSE", "SEMANTIC_RESPONSE"];
  const revisionLabels = { ORDINARY_CORRECTION: "Correct claim details", UNCERTAIN_ITEM_RESPONSE: "Clarify which item you purchased", RELIABLE_ITEM_RESPONSE: "Respond about the item", CATEGORY_RESPONSE: "Respond about the category", SEMANTIC_RESPONSE: "Answer the purpose question" };
  const responseLabels = { UNCERTAIN_ITEM_RESPONSE: "Update the item", RELIABLE_ITEM_RESPONSE: "Update the item", CATEGORY_RESPONSE: "Correct the category", SEMANTIC_RESPONSE: "Answer question" };
  const byId = id => document.getElementById(id);
  const businessDate = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Kolkata", year: "numeric", month: "2-digit", day: "2-digit" });
  const rangeDate = new Intl.DateTimeFormat("en-IN", { timeZone: "UTC", day: "numeric", month: "short", year: "numeric" });
  let claim = null, mode = "initial", draftAnchor = null, resolutionBinding = null, manager, refreshReads;
  let draftSubmissionDate = null;
  let draftEmployeeId = "", draftSubject = "";
  let dismissedReceiptToken = null;
  let receiptResponse = null;
  function text(tag, value) { const element = document.createElement(tag); if (value !== undefined) element.textContent = String(value); return element; }
  function notice(value) { byId("form-feedback").textContent = value; }
  function allowed(action) { return claim?.actions.some(item => item.action === action && item.available); }
  function responseAction(target) {
    const action = target?.context?.obligation?.action;
    return target?.evidence_support === "SUPPORTED" && Object.hasOwn(responseLabels, action)
      && target.actions.some(item => item.action === action && item.available) ? action : "";
  }
  function responseLabel(target) { return responseLabels[responseAction(target)] ?? ""; }
  function draftMatches() {
    return claim && draftAnchor && ["claim_id", "revision_id", "evidence_version", "status", "state_version"].every(field => claim.anchor[field] === draftAnchor[field]);
  }
  function updateInvoiceDateRange() {
    const input = byId("claim-invoice_date");
    const hint = byId("invoice-date-range");
    let latest = draftSubmissionDate;
    if (mode === "initial") {
      const today = Object.fromEntries(businessDate.formatToParts().map(({ type, value }) => [type, value]));
      latest = `${today.year}-${today.month}-${today.day}`;
    }
    input.max = latest ?? "";
    hint.hidden = !latest;
    if (!latest) {
      input.min = "";
      hint.textContent = "";
      return;
    }
    const [year, month, day] = latest.split("-").map(Number);
    // Day zero gives the last day of the month three months before the reference date.
    const earliest = new Date(Date.UTC(year, month - 3, 0));
    earliest.setUTCDate(Math.min(day, earliest.getUTCDate()));
    input.min = earliest.toISOString().slice(0, 10);
    hint.textContent = `Choose a date from ${rangeDate.format(earliest)} to ${rangeDate.format(new Date(`${latest}T00:00:00Z`))}.`;
  }
  function updateControls() {
    const state = manager.snapshot();
    const blocked = state.blocked || state.inFlight;
    const currentDraft = mode === "revision" && draftMatches();
    const staleDraft = mode === "revision" && !currentDraft;
    const canResolveIssue = Boolean(currentDraft && claim.context.active_inability_operation_id);
    const action = byId("revision-action").value;
    const canEdit = claim?.evidence_support === "SUPPORTED" && revisionActions.some(allowed);
    const canReport = allowed("COMPONENT_INABILITY");
    const retry = claim?.technical_retry;
    const canRetry = allowed("TECHNICAL_RETRY") && Boolean(retry?.admission_operation_id);
    byId("submit-evidence").disabled = blocked || (mode === "revision" && (!currentDraft || !allowed(action)));
    byId("invoice-issue-action").hidden = !canReport;
    byId("report-inability").disabled = blocked || !canReport;
    byId("cancel-claim").disabled = blocked || !allowed("CANCELLATION");
    byId("retry-action").hidden = !canRetry;
    byId("retry-claim").disabled = blocked || !canRetry;
    byId("retry-description").textContent = canRetry
      ? `${retry.question_kind === "J1" ? "The item category check" : "The reimbursement purpose check"} couldn’t finish. Retry it using your saved claim details.`
      : "";
    byId("claim-edit-action").hidden = !canEdit;
    byId("edit-selected").disabled = !canEdit;
    byId("edit-selected").textContent = responseLabel(claim) || "Edit claim details";
    byId("reported-issue-resolution").hidden = !canResolveIssue;
    byId("resolves-inability").disabled = !canResolveIssue;
    byId("resubmit-command").disabled = !state.slot || state.inFlight;
    byId("resubmit-command").textContent = state.slot?.phase === "settled" ? "Retry local retirement" : "Resubmit exact command";
    byId("forget-command").disabled = state.inFlight || (!state.blocked);
    byId("revision-controls").hidden = mode !== "revision";
    byId("revision-heading").hidden = mode !== "revision";
    byId("submit-evidence").textContent = mode === "initial" ? "Submit claim →" : "Submit revision →";
    window.JevUI?.setClaimFormMode(mode === "revision");
    byId("revision-subject").textContent = draftSubject;
    byId("revision-status").hidden = !staleDraft;
    byId("revision-status").textContent = !staleDraft ? ""
      : claim?.anchor.claim_id === draftAnchor?.claim_id
        ? "This claim changed after you opened the form. Your edits are still here."
        : "Open the claim this draft belongs to before submitting. Your edits are still here.";
    byId("open-latest-claim").hidden = !staleDraft || !draftEmployeeId;
    byId("revision-target").textContent = draftAnchor
      ? `Bound claim ${draftAnchor.claim_id} · Evidence version ${draftAnchor.evidence_version} · State version ${draftAnchor.state_version}`
      : "";
    const obligation = currentDraft ? claim.context.obligation : null;
    const question = obligation?.action === action ? obligation?.question_text : null;
    byId("revision-question").textContent = question ?? "";
    byId("revision-question").hidden = !question;
    byId("revision-response-hint").hidden = !currentDraft || action === "ORDINARY_CORRECTION" || !revisionActions.includes(action);
    updateInvoiceDateRange();
  }
  function setClaim(value) {
    if (!value || claim?.anchor.claim_id !== value.anchor.claim_id) byId("action-feedback").textContent = "";
    claim = value;
    if (!claim) { updateControls(); return; }
    const selected = byId("revision-action").value;
    const prompt = text("option", "Choose an update");
    prompt.value = "";
    prompt.disabled = true;
    prompt.hidden = true;
    const options = [prompt];
    for (const action of revisionActions) {
      if (!allowed(action) && selected !== action) continue;
      const option = text("option", allowed(action) ? revisionLabels[action] : `${revisionLabels[action]} (currently unavailable)`); option.value = action; option.disabled = !allowed(action); options.push(option);
    }
    byId("revision-action").replaceChildren(...options);
    byId("revision-action").value = selected;
    if (draftAnchor?.claim_id === claim.anchor.claim_id && byId("resolves-inability").checked && resolutionBinding !== claim.context.active_inability_operation_id) {
      byId("resolves-inability").checked = false; resolutionBinding = null;
      notice("The reported issue changed. Review it before marking it fixed.");
    }
    updateControls();
  }
  function renderState(state) {
    const active = document.activeElement;
    const activeCommandControl = ["submit-evidence", "report-inability", "cancel-claim", "retry-claim", "resubmit-command", "forget-command"].includes(active?.id);
    const card = byId("command-status");
    const receipt = !state.inFlight && state.receipt && state.receipt.token !== dismissedReceiptToken
      && (!state.slot || state.slot.token === state.receipt.token) ? state.receipt : null;
    const trackingCleared = !state.blocked && !receipt && active?.id === "forget-command";
    card.hidden = !state.blocked && !receipt && !trackingCleared;
    card.setAttribute("data-tone", (state.blocked && !state.inFlight) || receipt?.status >= 400 ? "attention" : "normal");
    byId("command-recovery").hidden = !state.blocked || state.inFlight;
    const panel = byId("retained-command");
    panel.hidden = !state.blocked || state.inFlight;
    panel.replaceChildren();
    if (state.slot && !state.inFlight) {
      const saved = text("details", undefined);
      saved.append(text("summary", "Saved request details"), text("p", `${state.slot.kind} · ${state.slot.endpoint} · ${state.slot.phase}`), text("p", state.slot.label));
      saved.append(text("p", `Operation: ${state.slot.operationId}. Navigation and input edits never replace this request.`));
      panel.append(saved);
    }
    if (state.storageError) panel.append(text("p", state.storageError));
    byId("receipt-toggle").hidden = !receipt;
    byId("receipt-dismiss").hidden = state.blocked || (!receipt && !trackingCleared);
    receiptResponse = null;
    if (receipt) renderReceipt(receipt);
    else setReceiptDetails(false);
    byId("receipt-answer").hidden = state.blocked || !receiptResponse;
    if (state.blocked || !receipt) byId("receipt-issues").hidden = true;
    if (state.blocked) {
      byId("receipt-summary").textContent = state.inFlight ? "Submitting your request…" : "Submission needs attention";
      byId("receipt-label").textContent = state.inFlight
        ? "Waiting for a response."
        : state.slot?.phase === "uncertain"
          ? "We couldn’t confirm whether the request was saved. Resubmit the original request before starting another."
          : "New submissions are paused until you resolve the saved request or the browser storage issue.";
    } else if (trackingCleared) {
      byId("receipt-summary").textContent = "Local request tracking cleared";
      byId("receipt-label").textContent = "";
    }
    updateControls();
    if (!card.hidden && activeCommandControl && (active.disabled || trackingCleared)) card.focus();
  }
  function setReceiptDetails(open) {
    byId("receipt-details").hidden = !open;
    byId("receipt-toggle").setAttribute("aria-expanded", String(open));
    byId("receipt-toggle").textContent = open ? "Hide developer details" : "Developer details";
  }
  function dismissReceipt(restoreFocus = false) {
    const state = manager.snapshot();
    if (state.blocked || byId("command-status").hidden) return;
    dismissedReceiptToken = state.receipt?.token ?? null;
    if (restoreFocus) {
      const heading = byId("view-claim-detail").hidden ? "workspace-title" : "current-title";
      byId(heading).focus({ preventScroll: true });
    }
    renderState(state);
  }
  function receiptSummary(receipt) {
    const body = receipt.body || {}, progression = body.progression;
    if (receipt.label.startsWith("Historical replay")) return "Previous submission found";
    if (receipt.label.startsWith("Committed incomplete")) return "Submission saved";
    if (receipt.label.startsWith("Request rejected")) return "The request was rejected";
    const definitive = receipt.label.startsWith("Definitive command result") || receipt.label.startsWith("Definitive rejection");
    if (!definitive) return "Submission needs attention";
    if (progression?.stop === "TECHNICAL_FAILURE") return "A claim check could not finish";
    const record = progression?.recorded_outcome;
    // Applied evaluations report the operation result separately from the claim status they recorded.
    const outcome = record?.outcome === "APPLIED"
      ? record.anchor?.status
      : record?.outcome ?? body.command_result?.outcome;
    if (outcome === "POLICY_RESTRICTION") {
      const anchor = record?.anchor ?? body.command_result?.anchor;
      if (anchor?.status === "POLICY_RESTRICTION") return "Claim closed · Policy restriction";
      if (!record && receipt.kind === "revision") return "Revision rejected · Policy restriction";
      return "Policy restriction recorded";
    }
    const labels = { PROCESSABLE: "Claim is eligible for processing.", NEED_INFO: "More information required", HUMAN_REVIEW: "Review required", CANCELLED: "Cancellation recorded", REFERRED: "Inability report recorded", ALREADY_REFERRED: "Inability report already recorded", INVALID: "Submitted evidence needs correction", DUPLICATE_CONFLICT: "Invoice line already claimed", STALE: "Claim changed - command not applied", NOT_EDITABLE: "Claim is not editable", ACTION_NOT_ALLOWED: "Action is not available", LIMIT_REACHED: "Response limit reached" };
    if (Object.hasOwn(labels, outcome)) return labels[outcome];
    if (body.command_result?.outcome === "ADMITTED") {
      return receipt.kind === "revision" ? "Revision submitted" : "Claim submitted";
    }
    return receipt.status >= 400 ? "The request was rejected" : "Response received";
  }
  function renderReceipt(receipt) {
    const summary = receiptSummary(receipt);
    const body = receipt.body && typeof receipt.body === "object" ? receipt.body : {};
    const issues = Array.isArray(body.command_result?.validation_issues) ? body.command_result.validation_issues : [];
    const resultAnchor = body.progression?.recorded_outcome?.anchor ?? body.command_result?.anchor;
    const currentAnchor = body.current_claim?.anchor;
    const matchingClaim = resultAnchor && currentAnchor
      && ["claim_id", "state_version", "evidence_version", "status"].every(field => resultAnchor[field] === currentAnchor[field])
      ? body.current_claim : null;
    const claimMessage = matchingClaim?.message;
    const restrictionMessage = body.progression?.recorded_outcome?.allowance_restriction_message
      ?? body.command_result?.allowance_restriction_message ?? claimMessage;
    const obligation = matchingClaim?.context?.obligation;
    const employeeId = matchingClaim?.evidence?.employee_id?.trim();
    if (summary === "More information required" && employeeId && currentAnchor.claim_id
      && revisionActions.includes(obligation?.action) && matchingClaim.actions?.some(item => item.action === obligation.action && item.available)) {
      receiptResponse = { claim_id: currentAnchor.claim_id, employee_id: employeeId, action: obligation.action };
    }
    byId("receipt-summary").textContent = summary;
    byId("receipt-label").textContent = {
      "Claim is eligible for processing.": window.JevUI?.paymentMessage,
      "Claim submitted": "Your claim was saved. No final decision was returned. Check My claims for the latest status.",
      "Revision submitted": "Your revision was saved. No final decision was returned. Check My claims for the latest status.",
      "Submission saved": "The checks did not finish. Check My claims for the latest status.",
      "Previous submission found": "This response shows the earlier result. Check My claims for the latest status.",
      "A claim check could not finish": "Open the claim in My claims to see whether you can retry the check.",
      "The request was rejected": "Review your entries and try again.",
      "Response received": "Check My claims for the latest status and any next steps.",
      "Invoice line already claimed": receipt.kind === "revision"
        ? "Another claim uses this invoice line. This revision was rejected."
        : "Another claim uses this invoice line. This submission did not create a new claim.",
      "Submitted evidence needs correction": "Correct the issues below and submit again.",
      "Claim closed · Policy restriction": restrictionMessage ?? "Open the claim in My claims to see why it was closed.",
      "Revision rejected · Policy restriction": restrictionMessage ?? "The last accepted claim details are still saved.",
      "Policy restriction recorded": restrictionMessage ?? "Open the claim in My claims for details.",
      "More information required": obligation?.question_text || (receiptResponse
        ? "Open the revision form to provide the requested information."
        : claimMessage ?? "Open the claim in My claims to see what information is needed."),
      "Review required": claimMessage ?? "Open the claim in My claims for details.",
    }[summary] ?? "";
    const issueList = byId("receipt-issues");
    const showIssues = summary === "Submitted evidence needs correction" && issues.length > 0;
    issueList.hidden = !showIssues;
    issueList.replaceChildren(...(showIssues ? issues.map(issue => text("li", issue.message)) : []));
    if (summary === "Submitted evidence needs correction" && !showIssues) {
      byId("receipt-label").textContent = "Review the entered evidence and try again.";
    }
    const panel = byId("command-receipt"); panel.replaceChildren();
    panel.append(text("h3", "Request"), text("p", `${receipt.kind} · ${receipt.endpoint} · HTTP ${receipt.status}`));
    if (!receipt.label.startsWith("Definitive") || body.progression?.diagnostic_configuration_issue) panel.append(text("p", receipt.label));
    if (body.error) panel.append(text("p", `${body.error.code}: ${body.error.message}`));
    if (body.command_result) {
      const result = body.command_result;
      panel.append(text("p", `Result: ${result.outcome} · ${result.reason_code}`));
      if (result.allowance_restriction_message) panel.append(text("p", result.allowance_restriction_message));
      if (issues.length) panel.append(text("h4", "Submitted evidence issues"));
      for (const issue of issues) {
        const location = Array.isArray(issue?.location) ? JSON.stringify(issue.location) : "unavailable";
        panel.append(text("p", `Location ${location} · ${issue?.code} · ${issue?.message}`));
      }
    }
    if (body.progression) {
      panel.append(text("h3", "Evaluation"), text("p", `${body.progression.stop} · ${body.progression.reason_code}`));
      for (const stage of Array.isArray(body.progression.stages) ? body.progression.stages : []) panel.append(text("p", [stage?.question_kind, stage?.completion, stage?.application_outcome].filter(Boolean).join(" · ")));
      if (body.progression.recorded_outcome?.allowance_restriction_message) panel.append(text("p", body.progression.recorded_outcome.allowance_restriction_message));
      if (body.progression.diagnostic_configuration_issue) panel.append(text("p", body.progression.diagnostic_configuration_issue.message));
    }
    // This snapshot belongs to the POST receipt, never to the selected current view.
    if (body.current_claim?.anchor) {
      panel.append(text("h3", "Claim at submission"), text("p", `${body.current_claim.anchor.status ?? "No completed decision recorded"} · ${body.current_claim.anchor.claim_id}`));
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
      if (kind === "revision" && !draftMatches()) throw new Error("View the latest claim before submitting this revision. Your edits are still here.");
      if (kind === "revision" && byId("resolves-inability").checked && resolutionBinding !== claim.context.active_inability_operation_id) throw new Error("Review the reported issue before marking it fixed.");
      if (fromForm) {
        updateInvoiceDateRange();
        const invoiceDate = byId("claim-invoice_date");
        if (invoiceDate.validity?.rangeUnderflow || invoiceDate.validity?.rangeOverflow) {
          invoiceDate.reportValidity();
          return;
        }
      }
      const spec = window.JevCommands.build(kind, { claim: kind === "revision" ? { ...claim, anchor: draftAnchor } : claim, raw: rawEvidence(), action: byId("revision-action").value, resolves: byId("resolves-inability").checked, inability: byId("inability-kind").value, reason: byId("cancellation-reason").value });
      await manager.submit(spec);
    } catch (error) { feedback.textContent = error.message; }
  }
  function openRevision(action = "") {
    if (!claim || byId("edit-selected").disabled || (action && !allowed(action))) return;
    const sameResponse = action && mode === "revision" && draftMatches() && byId("revision-action").value === action;
    if (!sameResponse) {
      if ((!action || Object.values(rawEvidence()).some(Boolean))
        && !window.confirm("Replace the form's entered evidence with the selected claim's current evidence? Any unsaved form edits will be replaced.")) return;
      for (const field of fields) byId(`claim-${field}`).value = claim.evidence[field] ?? "";
      mode = "revision"; draftAnchor = { ...claim.anchor }; resolutionBinding = null;
      draftSubmissionDate = claim.original_submission_date;
      const evidence = claim.evidence;
      draftEmployeeId = evidence.employee_id?.trim() ?? "";
      draftSubject = [evidence.invoice_item_name, evidence.merchant_name, evidence.invoice_number && `Invoice ${evidence.invoice_number}`]
        .filter(Boolean).join(" · ") || "Claim details";
      byId("revision-action").value = action;
      byId("resolves-inability").checked = false;
      notice("");
      updateControls();
    }
    window.JevUI?.showView("new-claim");
    const responseField = {
      UNCERTAIN_ITEM_RESPONSE: "invoice_item_name",
      RELIABLE_ITEM_RESPONSE: "invoice_item_name",
      CATEGORY_RESPONSE: "reimbursement_category",
      SEMANTIC_RESPONSE: "employee_justification",
    }[action];
    if (responseField) byId(`claim-${responseField}`).focus();
  }
  function openClaimRevision() { openRevision(responseAction(claim)); }
  function start(refresh) {
    refreshReads = refresh;
    // Access to sessionStorage itself can throw; treat it like any read failure.
    const storage = { getItem(key) { return window.sessionStorage.getItem(key); }, setItem(key, value) { window.sessionStorage.setItem(key, value); }, removeItem(key) { window.sessionStorage.removeItem(key); } };
    manager = window.JevCommands.createManager({ storage, fetcher: (...args) => window.fetch(...args), uuid: () => window.crypto.randomUUID(), changed: renderState, received: () => refreshReads() });
    byId("claim-form").addEventListener("submit", event => { event.preventDefault(); submit(mode); });
    byId("claim-invoice_date").addEventListener("focus", updateInvoiceDateRange);
    byId("clear-evidence").addEventListener("click", () => {
      for (const field of fields) byId(`claim-${field}`).value = "";
      byId("revision-action").value = "";
      byId("resolves-inability").checked = false;
      resolutionBinding = null;
      notice("");
      updateControls();
      byId("claim-employee_id").focus();
    });
    byId("new-claim").addEventListener("click", () => {
      mode = "initial"; draftAnchor = null; draftSubmissionDate = null; draftEmployeeId = ""; draftSubject = ""; resolutionBinding = null;
      byId("resolves-inability").checked = false; notice("Review the form details before submitting a new claim."); updateControls(); window.JevUI?.showView("new-claim");
    });
    byId("open-latest-claim").addEventListener("click", () => {
      if (mode === "revision" && draftAnchor && draftEmployeeId) {
        window.JevUI?.openClaim({ claim_id: draftAnchor.claim_id, employee_id: draftEmployeeId });
      }
    });
    byId("edit-selected").addEventListener("click", openClaimRevision);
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
    byId("receipt-toggle").addEventListener("click", () => setReceiptDetails(byId("receipt-details").hidden));
    byId("receipt-answer").addEventListener("click", () => {
      if (!receiptResponse || manager.snapshot().blocked) return;
      const response = receiptResponse;
      window.JevUI?.openClaim(response, current => {
        if (current.context?.obligation?.action === response.action) openRevision(response.action);
      });
    });
    byId("receipt-dismiss").addEventListener("click", () => dismissReceipt(true));
    renderState(manager.snapshot());
  }
  return { start, setClaim, receiptSummary, dismissReceipt, responseLabel, openClaimRevision };
})();
