const { test } = require('node:test');
const assert = require('node:assert/strict');
const { setup, memoryStorage, flush, respond, claim, bodyFor } = require('./ui_test_helpers.cjs');
const disclaimer = 'This score indicates how completely the clarification question was answered; it does not determine reimbursement eligibility or the final decision.';
const uiSetup = () => setup(true, memoryStorage(), true);
const operation = (id, outcome, attribution = 'CURRENT') => ({ operation_id: id, kind: 'J2_APPLICATION', occurred_at: '2026-10-31T12:00:00Z', support: 'SUPPORTED', outcome, reason_code: 'J2_UNRELATED', attribution, is_decision: true, produces_state: true });
const choice = (question_kind = 'J2') => ({ evaluation_id: `${question_kind}-evaluation`, question_kind, started_at: '2026-10-31T12:00:00Z', completion: 'CAPTURED', stored_disposition: 'COMPLETED', support: 'SUPPORTED', provenance_status: 'CAPTURED', attribution: 'HISTORICAL_EVIDENCE', input_anchor: claim().anchor, application_completion: 'RECORDED', finalization_completion: 'ABSENT', choice: {
  chosen_label: question_kind === 'J1' ? 'WELLNESS' : 'UNRELATED', confidence: '0.70000000000000001', margin: '0.30', min_confidence: '0.70', min_probability_margin: '0.30', confidence_passes: true, margin_passes: true, reliable: true, model_version: 'saved-model', interpreter_revision: 'saved-interpreter',
  probabilities: question_kind === 'J1' ? { WELLNESS: '0.7', SMARTPHONE: '0.1', BROADBAND: '0.02', MOBILE_BILL: '0.03', BUSINESS_HOTEL: '0.01', BUSINESS_TRANSPORT: '0.04', OTHER: '0.05', INSUFFICIENT_INFORMATION: '0.03', MIXED_ITEMS: '0.02' } : { SUPPORTED: '0.1', UNRELATED: '0.7', INCONSISTENT: '0.1', UNCLEAR: '0.1' },
} });
const diagnostic = (question_kind, completion, attribution = 'HISTORICAL_STATE') => ({ question_kind, completion, display_status: question_kind === 'J3' && completion === 'FAILURE' ? 'UNAVAILABLE' : completion, support: completion === 'UNSUPPORTED' ? 'UNSUPPORTED' : 'SUPPORTED', attribution, stored_disposition: 'STALE', subject_event_id: 'subject', anchor: claim().anchor, provenance: { question_text: '<b>Exact earlier question?</b>', earlier_evidence_anchor: { evidence_version: 1 }, accepted_anchor: { evidence_version: 2 } }, earlier_evidence: { justification: '<script>earlier()</script>' }, evidence: { justification: 'accepted response' }, probability: question_kind === 'J3' && completion === 'FINDING' ? '0.7300000000000000001' : null, score: question_kind === 'J4' && completion === 'FINDING' ? '1.7' : null, confidence: question_kind === 'J4' && completion === 'FINDING' ? '0.8' : null, probabilities: question_kind === 'J4' && completion === 'FINDING' ? { '0': '0.1', '1': '0.1', '2': '0.8' } : null, legend: { '0': 'No resolution', '1': 'Partial resolution', '2': 'Fully answered' }, failure: completion === 'FAILURE' ? { kind: 'PROVIDER_FAILURE', reason_code: 'TIMEOUT' } : null, disclaimer: question_kind === 'J4' ? disclaimer : null });
const historyData = (id = 'claim') => ({ claim_id: id, current_anchor: claim(id).anchor, revisions: [], events: [], operations: [], evaluations: [], diagnostics: [] });
const detailsData = (id = 'claim') => ({ ...historyData(id), message: 'Excluded purpose', current_reason_code: 'J2_UNRELATED', current_state_support: 'SUPPORTED', current_state_event_id: 'current', current_state_producer: operation('producer', 'POLICY_RESTRICTION'), current_decision: operation('decision', 'POLICY_RESTRICTION'), retained_semantic_reference: operation('retained', 'NEED_INFO', 'HISTORICAL_EVIDENCE') });

test('History and Decision Details preserve saved restriction explanations and unavailable provenance', () => {
  const ui = uiSetup(); const message = 'Attempted INR 3500.010 exceeds saved INR -0.01 for BROADBAND (MONTHLY 2026-09). <b>literal</b>';
  const data = detailsData(); data.message = message;
  data.operations = [{ ...operation('restriction', 'POLICY_RESTRICTION'), message, attempted_revision_id: 'attempted', attribution: 'HISTORICAL_EVIDENCE' }, { ...operation('unsupported', null), support: 'UNSUPPORTED', message: 'The recorded allowance-restriction amount explanation is unavailable.' }];
  data.current_decision = data.operations[0]; data.current_state_producer = data.operations[0];
  for (const [name, render] of [['history', ui.window.JevHistory.history], ['decision-details', ui.window.JevHistory.decisionDetails]]) {
    const panel = ui.el(`${name}-body`); render(panel, data);
    assert.ok(panel.textContent.includes(message)); assert.match(panel.textContent, /HISTORICAL_EVIDENCE/);
    assert.match(panel.textContent, /explanation is unavailable/); assert.equal(panel.find('b').length, 0);
  }
});

test('Decision Details keeps current authority separate from historical interpretations and favorable diagnostics', () => {
  const ui = uiSetup(); const data = detailsData(); data.evaluations = [choice('J1'), choice('J2')]; data.diagnostics = [diagnostic('J3', 'FINDING'), diagnostic('J4', 'FINDING')];
  ui.window.JevHistory.decisionDetails(ui.el('decision-details-body'), data);
  const panel = ui.el('decision-details-body'); const text = panel.textContent;
  for (const expected of ['Current state producer', 'Current decision', 'Retained semantic reference', 'POLICY_RESTRICTION', 'HISTORICAL_EVIDENCE', 'HISTORICAL_STATE', '0.70000000000000001', '0.7300000000000000001', 'saved-model', 'saved-interpreter', 'min confidence', 'min probability margin', 'confidence passes', 'margin passes', 'reliable', '1.7', '0.8', disclaimer]) assert.ok(text.includes(expected), expected);
  const tables = panel.find('table'); assert.equal(tables.length, 4);
  for (const kind of ['J1', 'J2']) for (const [name, probability] of Object.entries(choice(kind).choice.probabilities)) assert.ok(text.includes(name) && text.includes(probability));
  assert.match(text, /J3 and J4 do not change the claim decision/); assert.equal(panel.find('script').length, 0); assert.equal(panel.find('b').length, 0);
});

test('History retains failed typed captures, API collection order and independent execution completion', () => {
  const ui = uiSetup(); const data = historyData();
  data.revisions = [{ revision_id: 'failed', submitted_at: 'later timestamp first as supplied', evidence_version: null, action: 'SEMANTIC_RESPONSE', disposition: 'INVALID', capture_support: 'PARTIAL', capture: { type: 'dict', value: { entries: [['amount', { type: 'null', value: null }], ['employee', { type: 'str', value: '<img src=x onerror=evil()>' }]] } }, validation_issues: [{ location: ['invoice_item_amount'], code: 'invalid', message: 'Enter a valid amount' }] }, { revision_id: 'accepted', submitted_at: 'earlier timestamp second as supplied', evidence_version: 1, action: 'INITIAL', disposition: 'ACCEPTED', requested_reimbursement: '9999999999999999.99' }];
  data.operations = [operation('handoff', 'HANDOFF')]; data.events = [{ event_id: 'cancel-event', kind: 'CANCELLATION', occurred_at: 'event-time', from_status: 'NEED_INFO', to_status: 'CANCELLED', evidence_version: 1, support: 'SUPPORTED' }];
  data.evaluations = [
    { ...choice(), completion: 'INCOMPLETE', choice: null, application_completion: 'ABSENT' },
    { ...choice(), completion: 'CAPTURED', application_completion: 'ABSENT' },
    { ...choice(), completion: 'CAPTURED', application_completion: 'RECORDED', finalization_completion: 'ABSENT' },
    { ...choice(), support: 'UNSUPPORTED', completion: 'COMPLETED_UNATTESTED', choice: null },
    { ...choice(), failure: { kind: 'PROVIDER_FAILURE', reason_code: 'TIMEOUT' }, choice: null },
    { ...choice(), question_kind: 'J4', completion: 'FINDING', choice: null },
  ];
  ui.window.JevHistory.history(ui.el('history-body'), data); const panel = ui.el('history-body'); const text = panel.textContent;
  for (const expected of ['INVALID', 'ACCEPTED', 'PARTIAL', 'type', 'null', '<img src=x onerror=evil()>', '9999999999999999.99', 'Enter a valid amount', 'INCOMPLETE', 'CAPTURED', 'UNSUPPORTED', 'COMPLETED_UNATTESTED', 'HANDOFF', 'application completion', 'finalization completion', 'TIMEOUT', 'CANCELLATION']) assert.ok(text.includes(expected), expected);
  assert.ok(text.indexOf('later timestamp first') < text.indexOf('earlier timestamp second'));
  assert.equal(panel.find('img').length, 0); assert.match(text, /not a completed claim decision/);
  assert.match(text, /All evaluation execution records/); assert.match(text, /No saved interpretation returned/);
});

test('all diagnostic states retain stored disposition, attribution and no invented J3 confidence', () => {
  const ui = uiSetup(); const data = historyData();
  for (const kind of ['J3', 'J4']) for (const completion of ['ABSENT', 'INCOMPLETE', 'FAILURE', 'UNSUPPORTED', 'FINDING']) data.diagnostics.push(diagnostic(kind, completion));
  ui.window.JevHistory.history(ui.el('history-body'), data); const text = ui.el('history-body').textContent;
  for (const expected of ['ABSENT', 'INCOMPLETE', 'UNAVAILABLE', 'FAILURE', 'UNSUPPORTED', 'FINDING', 'STALE', 'HISTORICAL_STATE', disclaimer, 'earlier evidence', 'accepted response', 'subject']) assert.ok(text.includes(expected), expected);
  const j3Only = historyData(); j3Only.diagnostics = [diagnostic('J3', 'FINDING')];
  ui.window.JevHistory.history(ui.el('history-body'), j3Only);
  assert.doesNotMatch(ui.el('history-body').find('article')[0].children.filter(child => child.tag !== 'details').map(child => child.textContent).join(' '), /confidence/i);
  assert.match(ui.el('history-body').textContent, /not the probability that the claim decision is correct/);
});

test('missing current decision and empty histories are explicit without selecting the latest favorable finding', () => {
  const ui = uiSetup(); const data = detailsData(); data.current_decision = null; data.current_state_producer = null; data.retained_semantic_reference = null;
  data.diagnostics = [diagnostic('J4', 'FINDING')];
  ui.window.JevHistory.decisionDetails(ui.el('decision-details-body'), data);
  assert.match(ui.el('decision-details-body').textContent, /No current decision projected/);
  assert.match(ui.el('decision-details-body').textContent, /No records returned/);
});

async function select(ui, id = 'a') {
  ui.employee('employee'); respond(ui.calls.at(-1), { items: [{ ...claim(id), requested_reimbursement: '1000.00' }], offset: 0, next_offset: null }); await flush();
  ui.el('claims-body').find('button')[0].fire('click');
}
test('new panels load, clear selections immediately and reject stale successes and errors', async () => {
  const ui = uiSetup(); await select(ui);
  ui.el('tab-history').fire('click');
  const oldHistory = ui.calls.find(call => call.url === '/api/claims/a/history'); const oldDetails = ui.calls.find(call => call.url === '/api/claims/a/decision-details');
  assert.match(ui.el('history-body').textContent, /Loading/); assert.match(ui.el('decision-details-body').textContent, /Loading/);
  ui.employee('second employee');
  respond(ui.calls.at(-1), { items: [{ ...claim('b'), requested_reimbursement: '1000.00' }], offset: 0, next_offset: null }); await flush();
  ui.el('claims-body').find('button')[0].fire('click');
  ui.el('tab-history').fire('click');
  respond(ui.calls.find(call => call.url === '/api/claims/b/history'), historyData('b'));
  respond(ui.calls.find(call => call.url === '/api/claims/b/decision-details'), detailsData('b')); await flush();
  respond(oldHistory, { ...historyData('a'), revisions: [{ submitted_at: 'old', action: 'OLD_A', disposition: 'ACCEPTED' }] }); oldDetails.reject(new Error('old details failed')); await flush();
  assert.doesNotMatch(ui.el('history-body').textContent, /OLD_A/); assert.doesNotMatch(ui.el('decision-details-body').textContent, /old details failed/);
  assert.ok(ui.el('history-body').textContent.includes('b')); assert.equal(ui.el('decision-details-body').attributes['aria-busy'], 'false');
  ui.employee('third employee'); assert.match(ui.el('history-body').textContent, /Select a claim/); assert.match(ui.el('decision-details-body').textContent, /Select a claim/);
});

test('newer refresh errors replace loading while older same-selection results stay ignored', async () => {
  const ui = uiSetup(); await select(ui);
  ui.el('tab-history').fire('click');
  const oldHistory = ui.calls.find(call => call.url.endsWith('/history'));
  ui.el('refresh').fire('click');
  const latestDetails = ui.calls.filter(call => call.url.endsWith('/decision-details')).at(-1);
  const latestHistory = ui.calls.filter(call => call.url.endsWith('/history')).at(-1);
  respond(latestHistory, { error: { message: 'history unavailable' } }, 500); latestDetails.reject(new Error('details unavailable')); await flush();
  respond(oldHistory, historyData('obsolete')); await flush();
  assert.match(ui.el('history-body').textContent, /Read failed: history unavailable/); assert.match(ui.el('decision-details-body').textContent, /Read failed: details unavailable/);
});

test('post-command history refresh failures preserve receipts, retained identities and dirty drafts', async () => {
  const ui = uiSetup(); await select(ui);
  ui.el('tab-history').fire('click');
  const current = claim('a'); respond(ui.calls.find(call => call.url === '/api/claims/a'), current); await flush();
  ui.el('edit-selected').fire('click'); ui.el('claim-employee_justification').value = 'dirty revision draft';
  ui.el('cancel-claim').fire('click'); const post = ui.calls.at(-1); const request = JSON.parse(post.options.body);
  const oldHistory = ui.calls.find(call => call.url.endsWith('/history'));
  respond(post, bodyFor({ kind: 'cancellation', body: request })); await flush();
  const newHistory = ui.calls.filter(call => call.url.endsWith('/history')).at(-1); const newDetails = ui.calls.filter(call => call.url.endsWith('/decision-details')).at(-1);
  newHistory.reject(new Error('follow-up history failed')); newDetails.reject(new Error('follow-up details failed')); respond(oldHistory, historyData('obsolete')); await flush();
  assert.match(ui.el('command-receipt').textContent, /CANCELLED/); assert.match(ui.el('history-body').textContent, /follow-up history failed/);
  assert.equal(ui.el('claim-employee_justification').value, 'dirty revision draft');
  ui.el('new-claim').fire('click'); ui.el('claim-form').fire('submit'); const uncertainPost = ui.calls.at(-1); uncertainPost.reject(new Error('ambiguous')); await flush();
  const identity = ui.el('retained-command').textContent;
  for (const call of ui.calls.filter(call => /history|decision-details/.test(call.url))) call.reject(new Error('failed history'));
  await flush(); assert.equal(ui.el('retained-command').textContent, identity); assert.match(identity, /Persistence uncertain/);
});

test('leaving a claim clears its completed report receipt', async () => {
  const ui = uiSetup(); await select(ui);
  respond(ui.calls.find(call => call.url === '/api/claims/a'), claim('a'));
  await flush();
  ui.el('report-inability').fire('click');
  const post = ui.calls.at(-1);
  respond(post, bodyFor({ kind: 'inability', body: JSON.parse(post.options.body) }));
  await flush();
  assert.equal(ui.el('receipt-summary').textContent, 'Inability report recorded');
  assert.equal(ui.el('command-status').hidden, false);

  ui.el('back-to-claims').fire('click');
  assert.equal(ui.el('view-my-claims').hidden, false);
  assert.equal(ui.el('command-status').hidden, true);
  ui.el('nav-overview').fire('click');
  assert.equal(ui.el('command-status').hidden, true);
});


test('probability meters are visual only and preserve exact labels, order and complete evidence', () => {
  const ui = uiSetup(); const data = detailsData(); const saved = choice('J2');
  saved.choice.probabilities = { SUPPORTED: '0.70000000000000000001', UNRELATED: '0.29999999999999999999', UNCLEAR: '0', INCONSISTENT: '<svg onload=evil()>' };
  data.evaluations = [saved]; ui.window.JevHistory.decisionDetails(ui.el('decision-details-body'), data);
  const panel = ui.el('decision-details-body');
  assert.equal(panel.find('meter').length, 3);
  assert.equal(panel.find('meter')[0].attributes.value, '0.70000000000000000001');
  assert.match(panel.textContent, /0\.29999999999999999999/);
  assert.match(panel.textContent, /Visual unavailable/); assert.equal(panel.find('svg').length, 0);
  assert.ok(panel.textContent.includes('<svg onload=evil()>'));
  assert.match(panel.textContent, /J2 evidence & provenance/);
  assert.match(panel.textContent, /No J3 assessment recorded/); assert.match(panel.textContent, /No J4 assessment recorded/);
});

test('Explorer shows all checks and highlights the ones used in the decision', () => {
  const ui = uiSetup(); const data = detailsData();
  const earlier = choice('J1'); earlier.choice.chosen_label = 'INSUFFICIENT_INFORMATION';
  const later = choice('J1'); later.evaluation_id = 'matching-category'; later.choice.chosen_label = 'MOBILE_BILL'; later.attribution = 'HISTORICAL_STATE';
  const unclear = choice('J2'); unclear.choice.chosen_label = 'UNCLEAR';
  const supported = choice('J2'); supported.evaluation_id = 'supported-purpose'; supported.choice.chosen_label = 'SUPPORTED';
  supported.input_anchor = { ...supported.input_anchor, revision_id: 'accepted-answer', evidence_version: 2 };
  data.evaluations = [earlier, unclear, later, supported];
  data.operations = [
    { ...operation('category-match', 'HANDOFF'), kind: 'J1_OUTCOME_APPLICATION_RECORDED', evaluation_id: later.evaluation_id, reason_code: 'J1_MATCHING_COVERED_CATEGORY' },
    { ...operation('clarification-request', 'APPLIED'), kind: 'J2_OUTCOME_APPLICATION_RECORDED', evaluation_id: unclear.evaluation_id, after: { status: 'NEED_INFO' } },
    { ...operation('purpose-supported', 'HANDOFF'), kind: 'J2_OUTCOME_APPLICATION_RECORDED', evaluation_id: supported.evaluation_id, reason_code: 'J2_SUPPORTED' },
  ];
  data.current_anchor.status = 'PROCESSABLE';
  data.current_reason_code = 'FINAL_CHECKS_PASSED';
  data.current_decision = { ...operation('final', 'PROCESSABLE'), selected_j1_evaluation_id: later.evaluation_id, j2_evaluation_id: supported.evaluation_id };
  data.diagnostics = [
    { ...diagnostic('J3', 'FINDING'), evaluation_id: 'j3-first', probability: '0.62' },
    { ...diagnostic('J3', 'FINDING', 'CURRENT'), evaluation_id: 'j3-second' },
    { ...diagnostic('J3', 'ABSENT'), evaluation_id: null },
    {
      ...diagnostic('J4', 'FINDING'), evaluation_id: 'j4-first',
      provenance: { question_text: '<b>Exact earlier question?</b>', accepted_anchor: supported.input_anchor },
      evidence: { employee_justification: 'I visited a client site.' },
    },
  ];
  const panel = ui.el('decision-details-body');
  ui.window.JevHistory.decisionDetails(panel, data);
  assert.match(panel.children[0].textContent, /Eligible for processing This will be sent for payment\. What changed after you answered The category check matched Mobile bill\. .*After you answered, the purpose check passed\. No further action is needed\./);
  const [category, purpose, j3, j4] = panel.find('article');
  const [firstCheck, secondCheck] = category.children.find(child => child.tag === 'ol').children;
  assert.match(firstCheck.textContent, /^Check 1 Insufficient information Technical details/);
  assert.match(secondCheck.textContent, /^Check 2 Mobile bill Passed Matched the selected category\. Used in the current decision\./);
  const [firstPurpose, secondPurpose] = purpose.children.find(child => child.tag === 'ol').children;
  assert.match(firstPurpose.textContent, /^Check 1 Unclear More information was requested\./);
  assert.match(secondPurpose.textContent, /^Check 2 Purpose supported Passed/);
  assert.equal(secondCheck.className, 'check-used');
  assert.equal(secondPurpose.className, 'check-used');
  const [firstDiagnostic, secondDiagnostic, absentDiagnostic] = j3.children.filter(child => child.className === 'explorer-diagnostic');
  assert.match(firstDiagnostic.textContent, /^Check 1 62% policy support/);
  assert.match(secondDiagnostic.textContent, /^Check 2 · Current claim details 73% policy support/);
  assert.doesNotMatch(absentDiagnostic.textContent, /Check 3/);
  assert.match(j4.textContent, /Clarification answer.*Fully answered · 1.7 out of 2/);
  const rubric = j4.find('table')[0].textContent;
  assert.match(rubric, /0 · Didn’t address the question.*10%.*1 · Partly answered.*10%.*2 · Fully answered.*80%/);
  const question = j4.find('details').find(item => item.children[0]?.textContent === 'Question and answer');
  const technical = j4.find('details').find(item => item.children[0]?.textContent === 'Technical details');
  assert.equal(question.open, undefined);
  assert.match(question.textContent, /No written feedback was recorded/);
  assert.equal(technical.find('table').length, 1);
  assert.equal(question.find('dl')[0].textContent, 'Clarification question <b>Exact earlier question?</b> Employee’s answer I visited a client site.');
  assert.equal(j4.find('b').length, 0);
  assert.equal(category.find('details').filter(item => item.children[0]?.textContent === 'Technical details').length, 2);
  assert.equal(category.find('table').length, 2);
  data.diagnostics.at(-1).provenance.accepted_anchor = { ...supported.input_anchor, evidence_version: 1 };
  data.evaluations.push({ ...earlier, evaluation_id: "later-unapplied-check" });
  ui.window.JevHistory.decisionDetails(panel, data);
  assert.doesNotMatch(panel.children[0].textContent, /What changed after you answered/);
  const updatedCategory = panel.find('article')[0];
  const updatedChecks = updatedCategory.children.find(child => child.tag === 'ol').children;
  assert.match(updatedChecks[1].textContent, /^Check 2 Mobile bill Passed/);
  assert.equal(updatedChecks[1].className, 'check-used');
  assert.match(updatedChecks[2].textContent, /^Check 3/);
});

test('Decision shows claim status while details load and defers History until opened', async () => {
  const ui = uiSetup(); await select(ui);
  const getHistoryCalls = () => ui.calls.filter(call => call.url.endsWith('/history'));
  const details = ui.calls.find(call => call.url.endsWith('/decision-details'));
  assert.ok(details);
  assert.equal(getHistoryCalls().length, 0);

  ui.el('tab-decision').fire('click');
  const current = claim('a'); current.anchor.status = 'PROCESSABLE';
  respond(ui.calls.find(call => call.url === '/api/claims/a'), current);
  await flush();
  assert.match(ui.el('claim-decision-body').textContent, /Eligible for processing.*Loading check details/);
  assert.match(ui.el('decision-details-body').textContent, /Eligible for processing.*Loading check details/);

  respond(details, detailsData('a')); await flush();
  assert.doesNotMatch(ui.el('claim-decision-body').textContent, /Loading check details/);
  ui.el('tab-history').fire('click');
  ui.el('tab-decision').fire('click');
  ui.el('tab-history').fire('click');
  assert.equal(getHistoryCalls().length, 1);
});
