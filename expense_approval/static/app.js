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
  function values(parent, entries, className) {
    const list = node("dl", undefined, className);
    for (const [label, value] of entries) {
      const group = node("div");
      group.append(node("dt", label), node("dd", value === null || value === undefined ? "Not available" : value));
      list.append(group);
    }
    parent.append(list);
  }
  const categories = { WELLNESS: "Wellness", SMARTPHONE: "Smartphone", BROADBAND: "Broadband", MOBILE_BILL: "Mobile bill", BUSINESS_HOTEL: "Business hotel", BUSINESS_TRANSPORT: "Business transport" };
  const category = value => categories[value] ?? value;
  const statuses = { PROCESSABLE: "Eligible for processing", NEED_INFO: "More information needed", HUMAN_REVIEW: "Review required", POLICY_RESTRICTION: "Closed · Policy restriction", CANCELLED: "Cancelled", REFERRED: "Referred", TECHNICAL_FAILURE: "A check could not finish" };
  const paymentMessage = "This will be sent for payment.";
  function status(anchor) {
    return anchor?.status == null ? "No completed decision recorded" : statuses[anchor.status] ?? anchor.status;
  }
  function badge(anchor) {
    const pill = node("span", status(anchor), "status-pill");
    pill.setAttribute("data-status", anchor?.status ?? "PENDING");
    return pill;
  }
  const months = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
  function dateLabel(value) {
    const parts = /^(\d{4})-(\d\d)-(\d\d)$/.exec(value ?? "");
    const month = parts && months[Number(parts[2]) - 1];
    return month ? `${Number(parts[3])} ${month.slice(0, 3)} ${parts[1]}` : value ?? "Not available";
  }
  function groupAmount(value) {
    if (value == null) return "Not available";
    const parts = /^([+-]?)(\d+)(\.\d+)?$/.exec(value);
    if (!parts || parts[2].length <= 3) return String(value);
    const digits = parts[2];
    const prefix = digits.slice(0, -3).replace(/\B(?=(\d{2})+(?!\d))/g, ",");
    return `${parts[1]}${prefix},${digits.slice(-3)}${parts[3] ?? ""}`;
  }
  function amount(value, currency = "INR") {
    const display = node("span", undefined, "amount");
    if (value != null) display.append(node("small", currency));
    display.append(node("span", groupAmount(value)));
    return display;
  }
  function technical(parent, label) {
    const details = node("details", undefined, "technical");
    details.append(node("summary", label)); parent.append(details);
    return details;
  }
  function actionLink(label, callback, className = "text-button") {
    const button = node("button", label, className); button.type = "button";
    button.addEventListener("click", callback);
    return button;
  }
  function updateClaimBanner(claim) {
    byId("current-title").textContent = claim?.evidence.invoice_item_name || (claim && category(claim.reimbursement_category)) || "Selected claim";
    const kind = byId("claim-category"), merchant = byId("claim-merchant"), payment = byId("claim-payment");
    kind.hidden = !claim?.reimbursement_category;
    kind.textContent = kind.hidden ? "" : `${category(claim.reimbursement_category)} claim`;
    payment.hidden = !claim;
    payment.replaceChildren();
    merchant.hidden = true;
    merchant.textContent = "";
    selectedClaimDescription = "";
    if (!claim) { updateDescription(); return; }
    const source = [claim.evidence.merchant_name, claim.evidence.invoice_number && `Invoice ${claim.evidence.invoice_number}`].filter(Boolean);
    merchant.hidden = !source.length;
    merchant.textContent = source.join(" · ");
    payment.append(node("p", "Requested reimbursement", "supporting"), amount(claim.requested_reimbursement ?? claim.evidence.requested_reimbursement), badge(claim.anchor));
    selectedClaimDescription = [
      claim.evidence.invoice_item_name,
      category(claim.reimbursement_category),
      claim.requested_reimbursement == null ? null : `INR ${groupAmount(claim.requested_reimbursement)}`,
    ].filter(Boolean).join(" · ");
    updateDescription();
  }
  function renderCurrent(panel, claim) {
    updateClaimBanner(claim);
    const evidence = claim.evidence;
    const layout = node("div", undefined, "summary-layout");
    const invoice = node("section");
    invoice.append(node("h2", "Invoice details"));
    values(invoice, [["Employee", evidence.employee_id], ["Invoice date", dateLabel(claim.invoice_date ?? evidence.invoice_date)], ["Merchant", evidence.merchant_name], ["Invoice number / line", [evidence.invoice_number, evidence.invoice_line_number].filter(value => value != null).join(" / ") || null], ["Item amount · INR", groupAmount(evidence.invoice_item_amount)], ["Category", category(evidence.reimbursement_category ?? claim.reimbursement_category)]], "invoice-values");

    invoice.append(node("h2", "Your explanation"), node("p", evidence.employee_justification ?? "Not available", "evidence-quote"));
    if (claim.submitted_at) invoice.append(node("p", `Submitted ${dateLabel(claim.submitted_at.slice(0, 10))}`, "submitted-date"));
    const next = node("aside");
    const outcome = node("div", undefined, "notice");
    outcome.append(node("h2", claim.anchor.status === "PROCESSABLE" ? "Claim is eligible for processing." : status(claim.anchor)),
      node("p", claim.anchor.status === "PROCESSABLE" ? paymentMessage : claim.message ?? status(claim.anchor)));
    next.append(outcome);
    if (claim.anchor.status === null || claim.reason_code === "REVISION_ADMITTED_PENDING_EVALUATION") {
      next.append(node("p", "No completed decision recorded. No automatic background completion is promised.", "notice"));
    }
    if (claim.benefits_team_guidance) next.append(node("p", claim.benefits_team_guidance, "notice"));
    next.append(node("h2", "Next steps"));
    const context = claim.context;
    const actionsAvailable = claim.actions.some(action => action.available);
    const nextStep = () => {
      if (claim.anchor.status === "POLICY_RESTRICTION") return node("p", "This claim is closed, so it can’t be changed or cancelled.");
      if (context.obligation) return node("p", context.obligation.question_text || "This claim needs a response. Review the required action.", "notice");
      return node("p", actionsAvailable ? "Review the actions available for this claim." : "No employee action is currently available.");
    };
    next.append(nextStep());
    const responseLabel = window.JevCommandUI?.responseLabel(claim);
    if (responseLabel) next.append(actionLink(responseLabel, () => window.JevCommandUI.openClaimRevision(), "primary"));
    next.append(actionLink("Review actions →", () => setTab("actions", true)), actionLink("Understand this decision →", () => showView("decision-explorer")));
    layout.append(invoice, next); panel.replaceChildren(layout);
    const record = technical(panel, "Claim identifiers & saved evidence");
    values(record, [["Claim ID", claim.anchor.claim_id], ["Revision ID", claim.anchor.revision_id], ["Status code", claim.anchor.status], ["Reason", claim.reason_code], ["Submitted", claim.submitted_at], ["Original submission date", claim.original_submission_date], ["Evidence version", claim.anchor.evidence_version], ["State version", claim.anchor.state_version], ["Evidence support", claim.evidence_support]]);
    values(record, Object.entries(evidence).map(([key, value]) => [key.replaceAll("_", " "), value]));
    const actionsPanel = byId("action-evidence"); actionsPanel.replaceChildren();
    const actionsRecord = technical(actionsPanel, "Action availability, counters & context");
    values(actionsRecord, Object.entries(claim.counters).map(([key, value]) => [key.replaceAll("_", " "), `${value.used} / ${value.limit}`]));
    const contextPanel = node("section"); actionsRecord.append(contextPanel);
    values(contextPanel, [["Context mode", context.mode], ["Context reason", context.reason_code], ["Retained semantic attribution", context.last_semantic_decision_attribution], ["Active inability report", context.active_inability_operation_id]]);
    if (context.obligation) {
      const obligation = context.obligation;
      values(contextPanel, [["Action", obligation.action], ["Reason", obligation.reason_code], ["Outstanding question", obligation.question_text], ["Question revision", obligation.question_revision], ...Object.entries(obligation.fields)]);
    }
    const actionContext = byId("action-context");
    actionContext.replaceChildren(nextStep());
    const actions = node("ul");
    for (const action of claim.actions) actions.append(node("li", `${action.action}: ${action.available ? "Available" : "Unavailable"}${action.reason_code ? ` · ${action.reason_code}` : ""}${action.requires_candidate_validation ? " · Candidate validation required" : ""}`));
    actionsRecord.append(actions);
    if (claim.technical_retry) {
      values(actionsRecord, Object.entries(claim.technical_retry).filter(([name]) => name !== "target").map(([key, value]) => [key.replaceAll("_", " "), value]));
      values(actionsRecord, Object.entries(claim.technical_retry.target ?? {}).map(([key, value]) => [`Retry target ${key.replaceAll("_", " ")}`, value]));
    }
    const raw = technical(record, "Raw JSON");
    raw.append(node("pre", JSON.stringify(claim, null, 2)));
  }
  function periodLabel(item) {
    if (item.period_kind === null) return "No fixed-cap period";
    if (item.period_kind === "ANNUAL") return `Annual · ${item.year}`;
    if (item.period_kind === "MONTHLY" && months[item.month - 1]) return `Monthly · ${months[item.month - 1]} ${item.year}`;
    return "Period unavailable";
  }
  function usageBasisPoints(used, cap) {
    // Integer arithmetic is only for drawing the meter. The server supplies all amounts.
    const parts = value => typeof value === "string" && /^(\d+)(?:\.(\d+))?$/.exec(value);
    const left = parts(used), right = parts(cap);
    if (!left || !right) return null;
    const precision = Math.max(left[2]?.length ?? 0, right[2]?.length ?? 0);
    const scaled = match => BigInt(match[1] + (match[2] ?? "").padEnd(precision, "0"));
    const limit = scaled(right);
    if (!limit) return null;
    const usedAmount = scaled(left);
    return usedAmount >= limit ? "10000" : String(usedAmount * 10000n / limit);
  }
  function renderAllowances(panel, data, overview = false) {
    panel.replaceChildren();
    if (!overview) {
      const heading = node("div", undefined, "section-heading");
      heading.append(node("h2", `Balances in ${data.currency}`), node("p", "Balances do not reserve funds", "supporting")); panel.append(heading);
    }
    const cards = node("div", undefined, "allowance-grid");
    for (const item of data.items) {
      if (overview && item.cap === null) continue;
      const card = node("article", undefined, "allowance-card");
      card.append(node("h3", category(item.category)), node("p", periodLabel(item), "period"));
      if (item.cap === null) {
        card.append(node("p", "No fixed cap", "uncapped"), node("p", "Eligibility rules still apply."));
      } else {
        if (item.remaining == null) card.append(node("p", "Remaining unavailable", "uncapped"));
        else card.append(amount(item.remaining, data.currency), node("p", "Remaining", "supporting"));
        const ratio = usageBasisPoints(item.consumed, item.cap);
        if (ratio !== null) {
          const meter = node("meter", undefined, "allowance-meter");
          meter.setAttribute("min", "0"); meter.setAttribute("max", "10000"); meter.setAttribute("value", ratio);
          meter.setAttribute("aria-hidden", "true"); card.append(meter);
        }
        const amounts = node("p", undefined, "allowance-usage");
        amounts.append(node("span", `Used ${groupAmount(item.consumed)}`), node("span", `Limit ${groupAmount(item.cap)}`));
        card.append(amounts);
      }
      cards.append(card);
    }
    panel.append(cards);
    if (!data.items.length) panel.append(node("p", "No allowance categories were returned.", "empty-state"));
    if (overview) {
      const uncapped = data.items.filter(item => item.cap === null).map(item => category(item.category));
      if (uncapped.length) panel.append(node("p", `No fixed cap: ${uncapped.join(", ")}. Eligibility rules still apply.`, "balance-note"));
      return;
    }
    panel.append(node("p", "The allowance invoice date is separate from the date in your claim draft.", "date-note"));
    const saved = technical(panel, "Saved balance records");
    values(saved, [["Employee ID", data.employee_id], ["Invoice date", data.invoice_date], ["Currency", data.currency], ["Reservation", data.reservation ?? false]]);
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
    table.append(body); wrap.append(table); saved.append(wrap);
  }
  async function read(panelName, key, path, render, onSettled) {
    const panel = byId(`${panelName}-body`);
    const current = gate.begin(panelName, key);
    message(panel, "Loading…");
    panel.setAttribute("aria-busy", "true");
    try {
      const data = await window.JevReads.get(path);
      if (current()) render(panel, data);
    } catch (error) {
      if (current()) {
        const text = `Read failed: ${error.message} Use Refresh to try again.`;
        message(panel, text, "error");
        if (panelName === "claims") message(byId("overview-claims"), text, "error");
        if (panelName === "allowances") message(byId("overview-allowances"), text, "error");
        if (panelName === "decision-details") message(byId("claim-decision-body"), text, "error");
      }
    } finally {
      if (current()) {
        panel.setAttribute("aria-busy", "false");
        onSettled?.();
      }
    }
  }
  let historyRequested = false;
  function requestHistory() {
    if (historyRequested || !state.claim || !window.JevHistory) return;
    historyRequested = true;
    read("history", state.claim, `/api/claims/${encodeURIComponent(state.claim)}/history`, window.JevHistory.history);
  }
  function clear() {
    window.JevCommandUI?.setClaim(null);
    updateClaimBanner(null);
    byId("action-context").replaceChildren();
    byId("action-evidence").replaceChildren();
    byId("claims-count").textContent = "";
    byId("claims-title").textContent = state.employee ? `Claims for ${state.employee}` : "Claims";
    selectedRowButton = null;
    for (const id of ["overview-claims", "overview-allowances"]) message(byId(id), "Choose an employee to load this view.");
    for (const name of ["claims", "current", "allowances", "history", "decision-details", "claim-decision"]) {
      const panel = byId(`${name}-body`);
      panel.setAttribute("aria-busy", "false");
      message(panel, ["current", "history", "decision-details", "claim-decision"].includes(name) ? "Select a claim from My claims to view its records." : "Choose an employee to load this view.");
    }
  }
  function renderClaims(panel, page) {
    const count = page.items.length;
    byId("claims-title").textContent = `Claims for ${state.employee}`;
    byId("claims-count").textContent = `${count} ${count === 1 ? "claim" : "claims"} on this page`;
    function listing(target, overview = false) {
      target.replaceChildren();
      if (!count) target.append(node("p", "No claims on this page.", "empty-state"));
      const wrap = node("div", undefined, "table-wrap");
      const table = node("table", undefined, "claims-table");
      const head = node("thead"), headings = node("tr");
      const columns = [["Category / claim"], ["Invoice date"], ...(!overview ? [["Item amount · INR", "numeric"]] : []), ["Requested · INR", "numeric"], ["Status"]];
      for (const [label, style] of columns) { const cell = node("th", label, style); cell.scope = "col"; headings.append(cell); }
      const actionHeading = node("th"); actionHeading.scope = "col";
      actionHeading.append(node("span", "Open claim", "sr-only")); headings.append(actionHeading);
      head.append(headings); table.append(head);
      const body = node("tbody");
      for (const claim of page.items) {
        const id = claim.anchor.claim_id;
        const label = category(claim.reimbursement_category) || "Claim";
        const selected = state.claim === id;
        const row = node("tr", undefined, selected ? "selected-row" : undefined);
        const identity = node("th", label); identity.scope = "row";
        identity.append(node("small", id.length > 16 ? `${id.slice(0, 8)}…${id.slice(-5)}${selected ? " · Selected" : ""}` : id));
        row.append(identity, node("td", dateLabel(claim.invoice_date)));
        if (!overview) row.append(node("td", groupAmount(claim.invoice_item_amount), "numeric"));
        row.append(node("td", groupAmount(claim.requested_reimbursement), "numeric"));
        const statusCell = node("td"); statusCell.append(badge(claim.anchor));
        if (claim.anchor.status === "PROCESSABLE") statusCell.append(node("small", paymentMessage));
        else if (typeof claim.message === "string" && claim.message.trim()) {
          const serverMessage = node("details", undefined, "claim-list-message");
          serverMessage.append(node("summary", "Claim message"), node("p", claim.message));
          statusCell.append(serverMessage);
        }
        const openCell = node("td", undefined, "open-cell");
        const open = actionLink("Open →", () => {
          if (state.claim !== id) {
            state.claim = id;
            setTab("summary");
            refresh();
          }
          showView("claim-detail");
        }, "open-claim");
        open.setAttribute("aria-label", `Open ${label} claim ${id}`);
        if (selected && !overview) selectedRowButton = open;
        openCell.append(open); row.append(statusCell, openCell); body.append(row);
      }
      table.append(body); wrap.append(table);
      if (count) target.append(wrap);
      if (overview) return;
      const controls = node("div", undefined, "pagination");
      controls.append(node("span", `Page ${state.previous.length + 1}${page.limit ? ` · Up to ${page.limit} claims per page` : ""}`, "supporting"));
      const links = node("div", undefined, "heading-actions");
      const previous = node("button", "← Previous"); previous.type = "button"; previous.disabled = !state.previous.length;
      previous.addEventListener("click", () => { state.offset = state.previous.pop(); state.claim = null; setTab("summary"); refresh(); byId("claims-title").focus(); });
      const next = node("button", "Next →"); next.type = "button"; next.disabled = page.next_offset == null;
      next.addEventListener("click", () => { state.previous.push(state.offset); state.offset = page.next_offset; state.claim = null; setTab("summary"); refresh(); byId("claims-title").focus(); });
      links.append(previous, next); controls.append(links); target.append(controls);
    }
    listing(panel); listing(byId("overview-claims"), true);
  }
  function refresh(onCurrentClaim) {
    gate.invalidate(); clear();
    historyRequested = false;
    if (!state.employee) return;
    const employee = encodeURIComponent(state.employee);
    let decisionPending = Boolean(state.claim && window.JevHistory);
    read("claims", `${state.employee}:${state.offset}`, `/api/claims?employee_id=${employee}&limit=50&offset=${state.offset}`, renderClaims);
    if (state.claim) read("current", state.claim, `/api/claims/${encodeURIComponent(state.claim)}`, (panel, claim) => {
      renderCurrent(panel, claim);
      window.JevCommandUI?.setClaim(claim);
      if (decisionPending) {
        window.JevHistory.decisionPreview(byId("claim-decision-body"), claim);
        window.JevHistory.decisionPreview(byId("decision-details-body"), claim);
      }
      if (activeView === "claim-detail" && typeof onCurrentClaim === "function") onCurrentClaim(claim);
    });
    if (decisionPending) {
      message(byId("claim-decision-body"), "Loading decision…");
      read("decision-details", state.claim, `/api/claims/${encodeURIComponent(state.claim)}/decision-details`, (panel, data) => {
        window.JevHistory.decisionDetails(panel, data);
        window.JevHistory.decisionSummary(byId("claim-decision-body"), data);
      }, () => { decisionPending = false; });
    }
    if (activeTab === "history") requestHistory();
    if (state.date) read("allowances", `${state.employee}:${state.date}`, `/api/allowances?employee_id=${employee}&invoice_date=${encodeURIComponent(state.date)}`, (panel, data) => {
      renderAllowances(panel, data);
      renderAllowances(byId("overview-allowances"), data, true);
    });
    else { message(byId("allowances-body"), "Choose an invoice date to view allowances."); message(byId("overview-allowances"), "Choose an invoice date to view allowances."); }
  }
  function openClaim({ claim_id, employee_id }, onCurrentClaim) {
    if (state.employee !== employee_id) {
      state.employee = employee_id;
      state.offset = 0;
      state.previous = [];
      byId("employee-current").textContent = employee_id;
    }
    state.claim = claim_id;
    setTab(onCurrentClaim ? "actions" : "summary");
    showView("claim-detail");
    refresh(onCurrentClaim);
  }
  const tabs = ["summary", "history", "actions", "decision"];
  let activeTab = "summary";
  function setTab(name, focus = false) {
    activeTab = name;
    for (const key of tabs) {
      const tab = byId(`tab-${key}`);
      const selected = name === key;
      tab.setAttribute("aria-selected", String(selected));
      tab.tabIndex = selected ? 0 : -1;
      byId(`panel-${key}`).hidden = !selected;
    }
    if (name === "history") requestHistory();
    if (focus) byId(`tab-${name}`).focus();
  }
  const views = { overview: ["Overview"], "new-claim": ["New claim", "Enter one invoice item."], "my-claims": ["My claims"], "claim-detail": ["Selected claim"], allowances: ["Allowances"], "decision-explorer": ["Decision Explorer"] };
  let activeView = null, menuOpen = false, selectedRowButton = null, selectedClaimDescription = "";
  let revisingClaim = false;
  function viewTitle(name) { return name === "new-claim" && revisingClaim ? "Revise claim" : views[name][0]; }
  function setClaimFormMode(revising) {
    if (revisingClaim === revising) return;
    revisingClaim = revising;
    byId("nav-claim-form-label").textContent = viewTitle("new-claim");
    byId("overview-new").textContent = revising ? "Resume revision" : "+ New claim";
    if (activeView === "new-claim") {
      byId("workspace-title").textContent = viewTitle(activeView);
      updateDescription();
    }
  }
  function updateDescription() {
    const description = activeView === "decision-explorer" ? selectedClaimDescription
      : activeView === "new-claim" && revisingClaim ? "Update an existing claim." : views[activeView]?.[1];
    byId("workspace-description").textContent = description ?? "";
    byId("workspace-description").hidden = !description;
  }
  function updateViewControls() {
    byId("page-heading").hidden = activeView === "claim-detail";
    byId("overview-new").hidden = !["overview", "my-claims"].includes(activeView);
    byId("back-from-explorer").hidden = activeView !== "decision-explorer" || !state.claim;
    byId("explorer-claims").hidden = Boolean(state.claim);
    byId("open-explorer").hidden = !state.claim;
  }
  function showView(name, focus = true, updateHash = true) {
    if (!Object.prototype.hasOwnProperty.call(views, name)) name = "overview";
    if (name === "claim-detail" && !state.claim) name = "my-claims";
    if (activeView === name) {
      menuOpen = false; byId("sidebar").className = "sidebar"; byId("menu-toggle").setAttribute("aria-expanded", "false");
      return;
    }
    if (activeView !== null) window.JevCommandUI?.dismissReceipt();
    activeView = name;
    for (const key of Object.keys(views)) {
      byId(`view-${key}`).hidden = key !== name;
      if (key !== "claim-detail") byId(`nav-${key}`).setAttribute("aria-current", key === name || (key === "my-claims" && name === "claim-detail") ? "page" : "false");
    }
    byId("workspace-title").textContent = viewTitle(name);
    updateDescription();
    updateViewControls();
    const dateControl = byId("allowance-date-control"); dateControl.hidden = !["overview", "allowances"].includes(name);
    byId(name === "allowances" ? "allowances-date-host" : "overview-date-host").append(dateControl);
    menuOpen = false; byId("sidebar").className = "sidebar"; byId("menu-toggle").setAttribute("aria-expanded", "false");
    byId("view-announcement").textContent = `${viewTitle(name)} view`;
    if (updateHash && window.location && window.location.hash !== `#${name}`) window.location.hash = name;
    if (focus) {
      byId(name === "claim-detail" ? "current-title" : "workspace-title").focus();
      window.scrollTo?.(0, 0);
    }
  }
  function start() {
    window.JevCommandUI?.start(refresh);
    clear();
    for (const name of Object.keys(views).filter(key => key !== "claim-detail")) byId(`nav-${name}`).addEventListener("click", () => showView(name));
    byId("overview-new").addEventListener("click", () => showView("new-claim"));
    byId("open-claims").addEventListener("click", () => showView("my-claims"));
    byId("explorer-claims").addEventListener("click", () => showView("my-claims"));
    for (const id of ["open-allowances", "form-allowances"]) byId(id).addEventListener("click", () => showView("allowances"));
    byId("open-explorer").addEventListener("click", () => showView("decision-explorer"));
    byId("back-from-explorer").addEventListener("click", () => showView("claim-detail"));
    byId("back-to-claims").addEventListener("click", () => {
      showView("my-claims");
      selectedRowButton?.focus();
    });
    for (const [index, name] of tabs.entries()) {
      const tab = byId(`tab-${name}`);
      tab.addEventListener("click", () => setTab(name));
      tab.addEventListener("keydown", event => {
        const destinations = { ArrowRight: (index + 1) % tabs.length, ArrowLeft: (index + tabs.length - 1) % tabs.length, Home: 0, End: tabs.length - 1 };
        if (!Object.hasOwn(destinations, event.key)) return;
        event.preventDefault(); setTab(tabs[destinations[event.key]], true);
      });
    }
    setTab("summary");
    byId("menu-toggle").addEventListener("click", () => { menuOpen = !menuOpen; byId("sidebar").className = menuOpen ? "sidebar is-open" : "sidebar"; byId("menu-toggle").setAttribute("aria-expanded", String(menuOpen)); });
    byId("menu-toggle").addEventListener("keydown", event => { if (event.key === "Escape") { menuOpen = false; byId("sidebar").className = "sidebar"; byId("menu-toggle").setAttribute("aria-expanded", "false"); } });
    byId("sidebar").addEventListener("keydown", event => { if (event.key === "Escape") { menuOpen = false; byId("sidebar").className = "sidebar"; byId("menu-toggle").setAttribute("aria-expanded", "false"); byId("menu-toggle").focus(); } });
    window.addEventListener?.("hashchange", () => { const key = window.location.hash.slice(1); if (key !== "workspace-title") showView(key, true, false); });
    showView(window.location?.hash.slice(1) || "overview", false);
    const employeeForm = byId("employee-form"), employeeButton = byId("employee-switch");
    function editEmployee(open) {
      employeeForm.hidden = !open;
      employeeButton.setAttribute("aria-expanded", String(open));
      if (open) { byId("employee").value = state.employee; byId("employee").focus(); }
      else employeeButton.focus();
    }
    employeeButton.addEventListener("click", () => editEmployee(employeeForm.hidden));
    byId("employee-close").addEventListener("click", () => editEmployee(false));
    employeeForm.addEventListener("keydown", event => { if (event.key === "Escape") editEmployee(false); });
    byId("employee-form").addEventListener("submit", (event) => {
      event.preventDefault();
      const employee = byId("employee").value.trim();
      if (!employee) { byId("employee").focus(); return; }
      if (employee !== state.employee) {
        state.employee = employee; state.claim = null; state.offset = 0; state.previous = [];
        setTab("summary");
        if (activeView === "claim-detail") showView("my-claims", false);
      }
      byId("employee-current").textContent = employee;
      editEmployee(false); updateViewControls(); refresh();
    });
    byId("invoice-date").addEventListener("input", () => { state.date = byId("invoice-date").value; refresh(); });
    byId("refresh").addEventListener("click", refresh);
  }
  return { start, renderCurrent, renderAllowances, showView, openClaim, setClaimFormMode, category, status, paymentMessage };
})();
window.JevUI.start();
