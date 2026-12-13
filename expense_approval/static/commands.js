"use strict";
window.JevCommands = (() => {
  const storageKey = "jev.unresolved-command.v1";
  function plan(uuid) {
    const stage = () => ({ evaluation_id: uuid(), application_operation_id: uuid(), allowance_restriction_operation_id: uuid() });
    return { evaluation_run_id: uuid(), j1: stage(), j2: stage(), final_operation_id: uuid() };
  }
  function build(kind, { claim, raw, action, resolves, inability, reason } = {}, uuid = () => window.crypto.randomUUID()) {
    if (kind === "initial") return { kind, endpoint: "/api/claims", body: { admission_operation_id: uuid(), plan: plan(uuid), raw_input: raw } };
    if (!claim) throw new Error("Refresh and select a current claim first.");
    const selected = kind === "revision" ? action : { inability: "COMPONENT_INABILITY", cancellation: "CANCELLATION", retry: "TECHNICAL_RETRY" }[kind];
    if (!selected || !claim.actions.some(item => item.action === selected && item.available)) throw new Error("This action is not currently projected as available.");
    const prefix = `/api/claims/${encodeURIComponent(claim.anchor.claim_id)}`;
    if (kind === "revision") {
      const body = { admission_operation_id: uuid(), plan: plan(uuid), target: claim.anchor, context_event_id: claim.context.event_id, action, raw_input: raw };
      if (resolves) {
        if (!claim.context.active_inability_operation_id) throw new Error("No current inability report is available to resolve.");
        body.resolves_inability_operation_id = claim.context.active_inability_operation_id;
      }
      return { kind, endpoint: `${prefix}/revisions`, body };
    }
    if (kind === "inability") return { kind, endpoint: `${prefix}/component-inability`, body: { operation_id: uuid(), target: claim.anchor, context_event_id: claim.context.event_id, kind: inability } };
    if (kind === "cancellation") return { kind, endpoint: `${prefix}/cancellations`, body: { operation_id: uuid(), target: claim.anchor, cancellation_reason: reason } };
    if (kind === "retry") {
      const descriptor = claim.technical_retry;
      if (!descriptor?.admission_operation_id) throw new Error("No complete named retry descriptor is available.");
      return { kind, endpoint: `${prefix}/technical-retries`, body: { admission_operation_id: descriptor.admission_operation_id, target: descriptor.target, retry: { question_kind: descriptor.question_kind, failed_evaluation_id: descriptor.failed_evaluation_id }, plan: plan(uuid) } };
    }
    throw new Error("Unsupported command.");
  }
  const outcomes = {
    initial: ["ADMITTED", "POLICY_RESTRICTION", "INVALID", "DUPLICATE_CONFLICT"],
    revision: ["ADMITTED", "POLICY_RESTRICTION", "INVALID", "DUPLICATE_CONFLICT", "STALE", "NOT_EDITABLE", "ACTION_NOT_ALLOWED", "LIMIT_REACHED"],
    inability: ["REFERRED", "ALREADY_REFERRED", "STALE", "NOT_EDITABLE", "ACTION_NOT_ALLOWED"],
    cancellation: ["CANCELLED", "STALE", "NOT_EDITABLE"],
    retry: ["TECHNICAL_RETRY"],
  };
  const stops = ["ADMISSION_REJECTED", "DECIDED", "EMPLOYEE_ACTION", "TECHNICAL_FAILURE", "STALE", "SUPERSEDED", "BLOCKED", "INCOMPLETE_ATTEMPT", "HISTORICAL_REPLAY"];
  function classify(command, status, body) {
    const uncertain = { retire: false, uncertain: true, label: "Persistence uncertain. Keep this command for exact resubmission." };
    if (!body || typeof body !== "object") return uncertain;
    if ("request_operation_id" in body) {
      if (body.request_operation_id !== command.operationId || body.persistence !== "DETERMINED" || typeof body.replayed !== "boolean") return uncertain;
      const result = body.command_result;
      const progression = body.progression;
      if (status === 503 && body.error?.code === "PROVIDER_CONFIGURATION_REQUIRED" && progression === null) {
        if (result === null && body.replayed === false && ["initial", "revision"].includes(command.kind)) return {
          retire: false, uncertain: Boolean(command.uncertain), sourceKnown: Boolean(command.sourceKnown),
          label: command.uncertain || command.sourceKnown
            ? "Latest invocation configuration rollback confirmed. Earlier persistence remains unresolved; any previously known admission/source is preserved. Configure provider credentials, then resubmit this exact command."
            : "Latest invocation configuration rollback confirmed: no admission or response count accepted by this invocation. Configure provider credentials, then resubmit this exact command.",
        };
        if (result?.operation_id === command.operationId && outcomes[command.kind]?.includes(result.outcome)) return { retire: false, uncertain: false, sourceKnown: true, label: "Admission/source is known; progression is configuration blocked. Exact repetition may return history without continuing execution." };
        return uncertain;
      }
      if (![200, 201, 409, 422].includes(status) || body.error || !result || result.operation_id !== command.operationId || !outcomes[command.kind]?.includes(result.outcome) || typeof result.reason_code !== "string") return uncertain;
      if (!Array.isArray(result.validation_issues) || result.validation_issues.some(issue => !issue || !Array.isArray(issue.location) || typeof issue.message !== "string" || typeof issue.code !== "string")) return uncertain;
      if (progression !== null && (!progression || !stops.includes(progression.stop) || !Array.isArray(progression.stages) || typeof progression.reason_code !== "string")) return uncertain;
      if (command.kind === "retry" && progression === null) return uncertain;
      let label = status >= 400 ? "Definitive rejection received." : "Definitive command result received.";
      if (progression?.stop === "INCOMPLETE_ATTEMPT") label = "Committed incomplete execution. No automatic background completion is promised.";
      else if (body.replayed || progression?.stop === "HISTORICAL_REPLAY") label = "Historical replay received. Exact replay does not resume interrupted execution or imply a completed decision.";
      if (progression?.diagnostic_configuration_issue) label += " The corroborated business result is preserved; diagnostic configuration requires attention.";
      return { retire: true, uncertain: false, label };
    }
    const rejection = (status === 400 && body.error?.code === "INVALID_JSON") || (status === 422 && body.error?.code === "REQUEST_VALIDATION_FAILED") || (status === 404 && body.error?.code === "NOT_FOUND");
    if (rejection && !command.uncertain && !command.sourceKnown) return { retire: true, uncertain: false, label: "Request rejected before command execution." };
    return uncertain;
  }
  function createManager({ storage, fetcher, uuid, changed = () => {}, received = () => {} }) {
    let slot = null, receipt = null, inFlight = false, storageError = "";
    let storageAvailable = true;
    try {
      const saved = storage.getItem(storageKey);
      if (saved) {
        const value = JSON.parse(saved);
        if (!value || typeof value.token !== "string" || !outcomes[value.kind] || typeof value.serialized !== "string" || typeof value.operationId !== "string" || typeof value.endpoint !== "string") throw new Error("Invalid retained command");
        const request = JSON.parse(value.serialized);
        if (!value.endpoint.startsWith("/api/claims") || (request.admission_operation_id || request.operation_id) !== value.operationId) throw new Error("Invalid retained identity");
        slot = { ...value, uncertain: true, phase: "uncertain", label: "Recovered command: persistence uncertain. It has not been resubmitted." };
      }
    } catch {
      storageAvailable = false; storageError = "Retained storage could not be read. New commands are blocked; do not overwrite unresolved identities. Restore session storage access or explicitly forget the retained entry.";
    }
    const snapshot = () => ({ slot, receipt, inFlight, storageError, blocked: Boolean(slot) || !storageAvailable });
    function notify() { changed(snapshot()); }
    function save() {
      try { storage.setItem(storageKey, JSON.stringify(slot)); storageError = ""; storageAvailable = true; return true; }
      catch { storageError = "Session storage write failed. The exact command remains in memory; new commands are blocked. Keep this tab open and retry storage before dispatch."; return false; }
    }
    function remove() {
      try { storage.removeItem(storageKey); storageError = ""; storageAvailable = true; slot = null; return true; }
      catch { storageError = "Session storage removal failed. The retained identity has not been released. Retry local retirement; no POST will be sent."; return false; }
    }
    async function send() {
      if (!slot || inFlight) return;
      if (slot.phase === "settled") { remove(); notify(); return; }
      // Persist the original bytes and an uncertain dispatch marker before fetch.
      const command = slot;
      const previousUncertainty = command.uncertain;
      command.phase = "in-flight";
      if (!save()) { command.phase = "storage-blocked"; notify(); return; }
      inFlight = true; command.label = "Submitting. Navigation and editing do not change this frozen request."; notify();
      try {
        const response = await fetcher(command.endpoint, { method: "POST", headers: { "Content-Type": "application/json", Accept: "application/json" }, body: command.serialized });
        const body = await response.json();
        if (slot?.token !== command.token) return;
        const classification = classify({ ...command, uncertain: previousUncertainty }, response.status, body);
        receipt = { token: command.token, endpoint: command.endpoint, kind: command.kind, status: response.status, body, label: classification.label };
        command.uncertain = previousUncertainty || classification.uncertain;
        command.sourceKnown = command.sourceKnown || Boolean(classification.sourceKnown);
        command.label = classification.label;
        command.phase = classification.retire ? "settled" : "retained";
        if (classification.retire) remove(); else save();
        // View refreshes never own the receipt or decide retirement.
        try { received(receipt); } catch { /* A view failure cannot undo a POST receipt. */ }
      } catch {
        if (slot?.token === command.token) {
          command.uncertain = true; command.phase = "uncertain";
          command.label = "Persistence uncertain: no usable response was received. Resubmit only the exact retained command.";
          save();
          try { received(null); } catch { /* Invalidate reads even after ambiguous failures. */ }
        }
      } finally { inFlight = false; notify(); }
    }
    return {
      snapshot,
      async submit(spec) {
        if (slot || inFlight || !storageAvailable) throw new Error("Resolve or explicitly forget the retained command before starting another.");
        const serialized = JSON.stringify(spec.body);
        slot = { token: uuid(), kind: spec.kind, endpoint: spec.endpoint, serialized, operationId: spec.body.admission_operation_id || spec.body.operation_id, uncertain: false, phase: "prepared", label: "Prepared command" };
        return send();
      },
      resubmit: send,
      forget() { if (inFlight) return false; const removed = remove(); notify(); return removed; },
    };
  }
  return { build, plan, classify, createManager, storageKey };
})();
