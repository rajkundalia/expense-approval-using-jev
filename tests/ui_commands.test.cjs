const { test } = require('node:test');
const assert = require('node:assert/strict');
const { setup, memoryStorage, flush, respond, claim, bodyFor } = require('./ui_test_helpers.cjs');

function harness(storage = memoryStorage()) {
  const ui = setup(true, storage); const events = [];
  const manager = ui.window.JevCommands.createManager({ storage, uuid: ui.uuid, fetcher: ui.window.fetch, received: receipt => events.push(receipt) });
  return { ...ui, manager, events, build: (kind, options) => ui.window.JevCommands.build(kind, options, ui.uuid) };
}
function metadata(spec) { return { kind: spec.kind, operationId: spec.body.admission_operation_id || spec.body.operation_id, uncertain: false }; }

test('all five workflows bind full raw evidence, explicit actions, inability and named retry', () => {
  const h = harness(); const current = claim(); const raw = { ...current.evidence, requested_reimbursement: '0001.230', employee_justification: '  unchanged whitespace  ' };
  const initial = h.build('initial', { raw });
  assert.equal(initial.endpoint, '/api/claims'); assert.equal(initial.body.raw_input, raw);
  const slots = [initial.body.admission_operation_id, initial.body.plan.evaluation_run_id, ...Object.values(initial.body.plan.j1), ...Object.values(initial.body.plan.j2), initial.body.plan.final_operation_id];
  assert.equal(new Set(slots).size, 9); for (const id of slots) assert.match(id, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
  for (const action of ['ORDINARY_CORRECTION', 'UNCERTAIN_ITEM_RESPONSE', 'RELIABLE_ITEM_RESPONSE', 'CATEGORY_RESPONSE', 'SEMANTIC_RESPONSE']) {
    const revision = h.build('revision', { claim: current, raw, action, resolves: true });
    assert.equal(revision.body.action, action); assert.equal(revision.body.target, current.anchor);
    assert.equal(revision.body.context_event_id, 'context'); assert.equal(revision.body.resolves_inability_operation_id, 'report');
    assert.equal(revision.body.raw_input, raw);
  }
  const inability = h.build('inability', { claim: current, inability: 'COMPONENT_AMOUNT_UNIDENTIFIABLE' });
  assert.match(inability.endpoint, /component-inability$/); assert.equal(inability.body.kind, 'COMPONENT_AMOUNT_UNIDENTIFIABLE');
  assert.equal(inability.body.context_event_id, 'context');
  const cancellation = h.build('cancellation', { claim: current, reason: ' exact reason ' });
  assert.match(cancellation.endpoint, /cancellations$/); assert.equal(cancellation.body.cancellation_reason, ' exact reason ');
  const retry = h.build('retry', { claim: current });
  assert.match(retry.endpoint, /technical-retries$/); assert.equal(retry.body.admission_operation_id, 'source-admission');
  assert.equal(retry.body.retry.question_kind, 'J2'); assert.equal(retry.body.retry.failed_evaluation_id, 'failed-evaluation');
  assert.notEqual(retry.body.plan.j2.evaluation_id, 'failed-evaluation');
  current.actions = []; assert.throws(() => h.build('revision', { claim: current, raw, action: 'SEMANTIC_RESPONSE' }), /not currently/);
});

test('one frozen command survives edits, duplicate clicks and ambiguous network failure', async () => {
  const h = harness(); const raw = claim().evidence; const spec = h.build('initial', { raw });
  const sent = h.manager.submit(spec); const bytes = h.calls[0].options.body;
  raw.invoice_item_amount = '99';
  await assert.rejects(h.manager.submit(h.build('initial', { raw })), /retained/);
  await h.manager.resubmit(); assert.equal(h.calls.length, 1); assert.equal(h.manager.forget(), false);
  h.calls[0].reject(new Error('network')); await sent;
  assert.equal(h.manager.snapshot().slot.serialized, bytes); assert.equal(h.manager.snapshot().slot.uncertain, true);
  const replay = h.manager.resubmit(); assert.equal(h.calls[1].options.body, bytes);
  respond(h.calls[1], bodyFor(spec, { replayed: true }), 201); await replay;
  assert.equal(h.manager.snapshot().slot, null); assert.match(h.manager.snapshot().receipt.label, /does not resume/);
});

test('initial storage failure forbids dispatch; later write/removal failures retain identities', async () => {
  const h = harness(); const spec = h.build('initial', { raw: claim().evidence });
  h.storage.failSet = true; await h.manager.submit(spec); assert.equal(h.calls.length, 0);
  assert.ok(h.manager.snapshot().slot); const bytes = h.manager.snapshot().slot.serialized;
  h.storage.failSet = false; const pending = h.manager.resubmit(); assert.equal(h.calls[0].options.body, bytes);
  h.storage.failSet = true; h.calls[0].reject(new Error('lost')); await pending;
  assert.equal(h.manager.snapshot().slot.serialized, bytes); assert.match(h.manager.snapshot().storageError, /write failed/);
  h.storage.failSet = false; const replay = h.manager.resubmit();
  h.storage.failRemove = true; respond(h.calls[1], bodyFor(spec), 201); await replay;
  assert.equal(h.manager.snapshot().slot.phase, 'settled'); assert.ok(h.manager.snapshot().receipt);
  await h.manager.resubmit(); assert.equal(h.calls.length, 2); assert.ok(h.manager.snapshot().slot);
  h.storage.failRemove = false; await h.manager.resubmit(); assert.equal(h.manager.snapshot().slot, null);
});

test('reload restores an in-flight command as uncertain without automatically dispatching', async () => {
  const h = harness(); const spec = h.build('initial', { raw: claim().evidence });
  const first = h.manager.submit(spec); const bytes = h.calls[0].options.body;
  const recovered = harness(h.storage);
  assert.equal(recovered.calls.length, 0); assert.equal(recovered.manager.snapshot().slot.uncertain, true);
  assert.equal(recovered.manager.snapshot().slot.serialized, bytes);
  const repeated = recovered.manager.resubmit(); assert.equal(recovered.calls[0].options.body, bytes);
  respond(recovered.calls[0], bodyFor(spec, { replayed: true }), 201); await repeated;
  h.calls[0].reject(new Error('old tab gone')); await first;
});

test('unreadable or malformed retained storage blocks replacement until explicit forgetting', () => {
  const storage = memoryStorage(); storage.failGet = true; const h = harness(storage);
  assert.equal(h.manager.snapshot().blocked, true); assert.match(h.manager.snapshot().storageError, /could not be read/);
  storage.failRemove = true; assert.equal(h.manager.forget(), false);
  storage.failRemove = false; storage.failGet = false; assert.equal(h.manager.forget(), true);
  storage.setItem(h.window.JevCommands.storageKey, '{bad');
  assert.equal(harness(storage).manager.snapshot().blocked, true);
});

test('classification distinguishes definitive results, rejections, incomplete and diagnostic-only issues', () => {
  const h = harness();
  for (const kind of ['initial', 'revision', 'inability', 'cancellation', 'retry']) {
    const spec = h.build(kind, { claim: claim(), raw: claim().evidence, action: 'SEMANTIC_RESPONSE', inability: 'INSEPARABLE_BUNDLE' });
    assert.equal(h.window.JevCommands.classify(metadata(spec), kind === 'initial' ? 201 : 200, bodyFor(spec)).retire, true);
  }
  const spec = h.build('revision', { claim: claim(), raw: claim().evidence, action: 'SEMANTIC_RESPONSE' });
  for (const [status, outcome] of [[422, 'INVALID'], [409, 'STALE'], [200, 'POLICY_RESTRICTION']]) {
    const body = bodyFor(spec); body.command_result.outcome = outcome;
    assert.equal(h.window.JevCommands.classify(metadata(spec), status, body).retire, true);
  }
  const incomplete = bodyFor(spec, { progression: { stop: 'INCOMPLETE_ATTEMPT', reason_code: 'CAPTURE_ABSENT', stages: [] } });
  const result = h.window.JevCommands.classify(metadata(spec), 200, incomplete);
  assert.equal(result.retire, true); assert.match(result.label, /Committed incomplete/);
  const diagnostic = bodyFor(spec, { progression: { stop: 'DECIDED', reason_code: 'DONE', stages: [], diagnostic_configuration_issue: { code: 'PROVIDER_CONFIGURATION_REQUIRED' } } });
  assert.match(h.window.JevCommands.classify(metadata(spec), 200, diagnostic).label, /business result is preserved/);
});

test('configuration rollback keeps exact command for resubmission without changing IDs', async () => {
  const h = harness(); const spec = h.build('initial', { raw: claim().evidence }); const pending = h.manager.submit(spec);
  const rollback = bodyFor(spec, { command_result: null, error: { code: 'PROVIDER_CONFIGURATION_REQUIRED', message: 'Configure credentials' } });
  respond(h.calls[0], rollback, 503); await pending;
  assert.equal(h.manager.snapshot().slot.uncertain, false); assert.match(h.manager.snapshot().receipt.label, /rollback confirmed/);
  const bytes = h.calls[0].options.body; const repeated = h.manager.resubmit(); assert.equal(h.calls[1].options.body, bytes);
  respond(h.calls[1], bodyFor(spec), 201); await repeated; assert.equal(h.manager.snapshot().slot, null);
});

test('plain errors preserve earlier uncertainty and configuration-blocked admissions stay retained', () => {
  const h = harness(); const spec = h.build('initial', { raw: claim().evidence }); const meta = metadata(spec);
  for (const [status, code] of [[400, 'INVALID_JSON'], [422, 'REQUEST_VALIDATION_FAILED'], [404, 'NOT_FOUND']]) {
    assert.equal(h.window.JevCommands.classify(meta, status, { error: { code } }).retire, true);
    assert.equal(h.window.JevCommands.classify({ ...meta, uncertain: true }, status, { error: { code } }).retire, false);
  }
  for (const [status, code] of [[409, 'COMMAND_IDENTITY_CONFLICT'], [500, 'INTERNAL_ERROR'], [503, 'DATABASE_BUSY'], [503, 'PROVIDER_CONFIGURATION_REQUIRED']]) assert.equal(h.window.JevCommands.classify(meta, status, { error: { code } }).retire, false);
  assert.equal(h.window.JevCommands.classify(meta, 201, bodyFor(spec, { persistence: 'UNDETERMINED' })).retire, false);
  assert.equal(h.window.JevCommands.classify(meta, 201, bodyFor(spec, { request_operation_id: 'another' })).retire, false);
  const known = bodyFor(spec, { error: { code: 'PROVIDER_CONFIGURATION_REQUIRED' } });
  assert.match(h.window.JevCommands.classify(meta, 503, known).label, /source is known/);
});

test('UI keeps raw and dirty inputs, explicitly binds revisions and preserves receipts across failed refreshes', async () => {
  const ui = setup(true); const c = claim();
  ui.window.JevCommandUI.setClaim(c); ui.el('edit-selected').fire('click');
  ui.el('claim-employee_justification').value = '  dirty revised explanation  ';
  ui.el('claim-invoice_item_amount').value = '0012.300';
  ui.el('revision-action').value = 'SEMANTIC_RESPONSE'; ui.el('revision-action').fire('change');
  ui.el('resolves-inability').checked = true; ui.el('resolves-inability').fire('change');
  ui.window.JevCommandUI.setClaim(null); assert.equal(ui.el('submit-evidence').disabled, true);
  ui.window.JevCommandUI.setClaim(c);
  assert.equal(ui.el('claim-employee_justification').value, '  dirty revised explanation  ');
  assert.equal(ui.el('revision-action').value, 'SEMANTIC_RESPONSE'); assert.equal(ui.el('resolves-inability').checked, true);
  ui.el('claim-form').fire('submit'); const post = ui.calls[0]; const request = JSON.parse(post.options.body);
  assert.equal(request.action, 'SEMANTIC_RESPONSE'); assert.equal(request.resolves_inability_operation_id, 'report');
  assert.equal(request.raw_input.invoice_item_amount, '0012.300'); assert.equal(request.raw_input.employee_justification, '  dirty revised explanation  ');
  ui.employee('another employee'); assert.equal(ui.el('submit-evidence').disabled, true);
  const body = bodyFor({ kind: 'revision', body: request }, { current_claim: c });
  body.command_result.outcome = 'INVALID'; body.command_result.validation_issues = [{ location: ['raw_input', 'invoice_item_amount', 0], code: 'bad_money', message: '<b>Invalid amount</b>' }];
  respond(post, body, 422); await flush();
  assert.match(ui.el('command-receipt').textContent, /INVALID/);
  assert.ok(ui.el('command-receipt').textContent.includes('["raw_input","invoice_item_amount",0] · bad_money · <b>Invalid amount</b>'));
  assert.equal(ui.el('command-receipt').find('b').length, 0);
  assert.equal(ui.el('command-receipt').find('button').length, 0);
  assert.match(ui.el('current-body').textContent, /Select a claim/);
  const latest = ui.calls.at(-1); latest.reject(new Error('refresh failed')); await flush();
  assert.match(ui.el('command-receipt').textContent, /INVALID/);
  assert.equal(ui.el('claim-invoice_item_amount').value, '0012.300');
});

test('new POST arrival invalidates older reads and never installs its older claim projection', async () => {
  const ui = setup(true); ui.employee('employee');
  respond(ui.calls[0], { items: [{ ...claim(), requested_reimbursement: '1000.00' }], offset: 0, next_offset: null }); await flush();
  ui.el('claims-body').find('button')[0].fire('click');
  const oldRead = ui.calls.find(call => call.url === '/api/claims/claim');
  respond(oldRead, claim()); await flush();
  ui.el('cancel-claim').fire('click'); const post = ui.calls.at(-1);
  ui.el('refresh').fire('click'); const pendingRead = ui.calls.at(-1);
  const request = JSON.parse(post.options.body);
  const oldProjection = claim(); oldProjection.message = 'OLD POST PROJECTION';
  respond(post, bodyFor({ kind: 'cancellation', body: request }, { current_claim: oldProjection })); await flush();
  respond(pendingRead, { ...claim(), message: 'STALE READ' }); await flush();
  assert.doesNotMatch(ui.el('current-body').textContent, /OLD POST PROJECTION|STALE READ/);
  assert.match(ui.el('command-receipt').textContent, /OLD POST PROJECTION/);
  const fresh = ui.calls.at(-1); respond(fresh, { ...claim(), message: 'FRESH CURRENT READ' }); await flush();
  assert.match(ui.el('current-body').textContent, /FRESH CURRENT READ/);
});

test('new inability report requires a new explicit resolution assertion', () => {
  const ui = setup(true); const c = claim(); ui.window.JevCommandUI.setClaim(c); ui.el('edit-selected').fire('click');
  assert.equal(ui.el('reported-issue-resolution').hidden, false);
  ui.el('resolves-inability').checked = true; ui.el('resolves-inability').fire('change');
  ui.window.JevCommandUI.setClaim({ ...c, context: { ...c.context, active_inability_operation_id: 'different-report' } });
  assert.equal(ui.el('resolves-inability').checked, false); assert.match(ui.el('form-feedback').textContent, /reported issue changed/);
  ui.window.JevCommandUI.setClaim({ ...c, context: { ...c.context, active_inability_operation_id: null } });
  assert.equal(ui.el('reported-issue-resolution').hidden, true);
  assert.equal(ui.el('resolves-inability').disabled, true);
});

test('unusable response bodies remain retained and do not crash the result view', async () => {
  const ui = setup(true);
  ui.el('claim-form').fire('submit'); respond(ui.calls[0], null, 200); await flush();
  assert.match(ui.el('retained-command').textContent, /Persistence uncertain/);
  assert.equal(ui.el('submit-evidence').disabled, true);
  ui.el('forget-command').fire('click'); assert.equal(ui.el('submit-evidence').disabled, false);
  ui.el('claim-form').fire('submit');
  const request = JSON.parse(ui.calls[1].options.body);
  respond(ui.calls[1], bodyFor({ kind: 'initial', body: request }, { command_result: { operation_id: request.admission_operation_id, outcome: 'ADMITTED', reason_code: 'bad', validation_issues: [null] } }), 201);
  await flush(); assert.match(ui.el('retained-command').textContent, /Persistence uncertain/);
});

test('known configuration-blocked source is not erased by a later plain rejection', async () => {
  const h = harness(); const spec = h.build('initial', { raw: claim().evidence }); const pending = h.manager.submit(spec);
  respond(h.calls[0], bodyFor(spec, { error: { code: 'PROVIDER_CONFIGURATION_REQUIRED' } }), 503); await pending;
  const repeated = h.manager.resubmit(); respond(h.calls[1], { error: { code: 'NOT_FOUND' } }, 404); await repeated;
  assert.ok(h.manager.snapshot().slot); assert.equal(h.manager.snapshot().slot.sourceKnown, true);
});

test('separate retry commands use separate local tokens despite sharing a source admission ID', async () => {
  const h = harness(); const first = h.build('retry', { claim: claim() }); const pending = h.manager.submit(first);
  const token = h.manager.snapshot().slot.token;
  respond(h.calls[0], bodyFor(first, { progression: { stop: 'INCOMPLETE_ATTEMPT', reason_code: 'CAPTURE_ABSENT', stages: [] } })); await pending;
  assert.equal(h.manager.snapshot().slot, null); assert.match(h.manager.snapshot().receipt.label, /Committed incomplete/);
  const second = h.build('retry', { claim: claim() }); const next = h.manager.submit(second);
  assert.notEqual(h.manager.snapshot().slot.token, token); assert.equal(first.body.admission_operation_id, second.body.admission_operation_id);
  assert.notEqual(first.body.plan.evaluation_run_id, second.body.plan.evaluation_run_id);
  respond(h.calls[1], bodyFor(second)); await next;
});

for (const [field, replacement] of [['evidence_version', 2], ['state_version', 3], ['revision_id', 'new-revision'], ['status', 'HUMAN_REVIEW'], ['claim_id', 'another-claim']]) {
  test(`revision draft blocks changed ${field} without rebasing entered evidence`, async () => {
    const ui = setup(true); const original = claim();
    ui.window.JevCommandUI.setClaim(original); ui.el('edit-selected').fire('click');
    const boundTarget = 'Bound claim claim · Evidence version 1 · State version 2';
    assert.equal(ui.el('revision-target').textContent, boundTarget);
    ui.el('claim-employee_justification').value = 'dirty evidence from original anchor';
    ui.el('revision-action').value = 'SEMANTIC_RESPONSE'; ui.el('revision-action').fire('change');
    // Mutate the original object too: the draft must retain an independent copy.
    original.anchor[field] = replacement;
    ui.window.JevCommandUI.setClaim(original);
    assert.equal(ui.el('submit-evidence').disabled, true);
    assert.equal(ui.el('workspace-title').textContent, 'Revise claim');
    assert.match(ui.el('revision-status').textContent, /Your edits are still here/);
    assert.equal(ui.el('revision-target').textContent, boundTarget);
    assert.equal(ui.el('claim-employee_justification').value, 'dirty evidence from original anchor');
    ui.el('claim-form').fire('submit'); await flush();
    assert.equal(ui.calls.length, 0); assert.match(ui.el('form-feedback').textContent, /View the latest claim/);
    ui.window.JevCommandUI.setClaim(null);
    assert.equal(ui.el('revision-target').textContent, boundTarget);
    ui.window.JevCommandUI.setClaim(claim('elsewhere'));
    assert.equal(ui.el('revision-target').textContent, boundTarget);
    ui.window.JevCommandUI.setClaim(original);
    assert.equal(ui.el('submit-evidence').disabled, true);
    assert.equal(ui.el('claim-employee_justification').value, 'dirty evidence from original anchor');
  });
}

test('local cancellation, inability and named retry failures are reported in Actions', async () => {
  const unavailable = 'This action is not currently projected as available.';
  for (const [button, target, expected] of [
    ['cancel-claim', { ...claim(), actions: [] }, unavailable],
    ['report-inability', { ...claim(), actions: [] }, unavailable],
    ['retry-claim', { ...claim(), technical_retry: null }, 'No complete named retry descriptor is available.'],
  ]) {
    const ui = setup(true);
    ui.el('form-feedback').textContent = 'Draft feedback';
    ui.window.JevCommandUI.setClaim(target);
    // Simulate a stale activation after the projected action becomes unavailable.
    ui.el(button).fire('click'); await flush();
    assert.equal(ui.el('action-feedback').textContent, expected);
    assert.equal(ui.el('form-feedback').textContent, 'Draft feedback');
    assert.equal(ui.el('command-status').hidden, true);
    assert.equal(ui.el('command-receipt').textContent, '');
    assert.equal(ui.calls.length, 0);
    ui.window.JevCommandUI.setClaim(null);
    assert.equal(ui.el('action-feedback').textContent, '');
  }
});

test('unchanged full anchor refresh preserves dirty draft and explicit selected action', async () => {
  const ui = setup(true); const original = claim();
  ui.window.JevCommandUI.setClaim(original); ui.el('edit-selected').fire('click');
  ui.el('claim-employee_justification').value = '  dirty explanation  ';
  ui.el('revision-action').value = 'SEMANTIC_RESPONSE'; ui.el('revision-action').fire('change');
  ui.window.JevCommandUI.setClaim(null);
  ui.window.JevCommandUI.setClaim({ ...original, anchor: { ...original.anchor } });
  assert.equal(ui.el('submit-evidence').disabled, false);
  assert.equal(ui.el('revision-action').value, 'SEMANTIC_RESPONSE');
  assert.equal(ui.el('claim-employee_justification').value, '  dirty explanation  ');
  ui.el('claim-form').fire('submit'); const request = JSON.parse(ui.calls[0].options.body);
  assert.deepEqual(request.target, original.anchor);
  assert.equal(request.raw_input.employee_justification, '  dirty explanation  ');
  respond(ui.calls[0], bodyFor({ kind: 'revision', body: request })); await flush();
});

test('only confirmed explicit evidence reload establishes a new revision binding', async () => {
  const ui = setup(true); const original = claim();
  ui.window.JevCommandUI.setClaim(original); ui.el('edit-selected').fire('click');
  ui.el('claim-employee_justification').value = 'old dirty evidence';
  ui.el('revision-action').value = 'SEMANTIC_RESPONSE';
  const latest = { ...original, anchor: { ...original.anchor, revision_id: 'revision-2', evidence_version: 2, state_version: 4 }, evidence: { ...original.evidence, employee_justification: 'new server evidence' } };
  ui.window.JevCommandUI.setClaim(latest);
  ui.window.confirm = () => false; ui.el('edit-selected').fire('click');
  assert.equal(ui.el('claim-employee_justification').value, 'old dirty evidence');
  assert.equal(ui.el('submit-evidence').disabled, true);
  ui.window.confirm = () => true; ui.el('edit-selected').fire('click');
  assert.equal(ui.el('claim-employee_justification').value, 'new server evidence');
  assert.equal(ui.el('revision-action').value, 'SEMANTIC_RESPONSE');
  assert.equal(ui.el('submit-evidence').disabled, false);
  ui.el('claim-form').fire('submit'); const request = JSON.parse(ui.calls[0].options.body);
  assert.deepEqual(request.target, latest.anchor); assert.equal(request.raw_input.employee_justification, 'new server evidence');
  respond(ui.calls[0], bodyFor({ kind: 'revision', body: request })); await flush();
});

test('claim actions prioritize the clarification and show retry only for an available failed check', () => {
  const ui = setup(true);
  const current = { ...claim(), technical_retry: null };
  ui.window.JevCommandUI.setClaim(current);
  assert.equal(ui.el('edit-selected').textContent, 'Answer question');
  assert.equal(ui.el('invoice-issue-action').hidden, false);
  assert.equal(ui.el('retry-action').hidden, true);
  ui.el('edit-selected').fire('click');
  assert.equal(ui.el('revision-action').value, 'SEMANTIC_RESPONSE');
  assert.equal(ui.document.activeElement, ui.el('claim-employee_justification'));

  const failed = claim();
  failed.context.obligation = null;
  failed.actions = failed.actions.filter(action => action.action === 'TECHNICAL_RETRY');
  ui.window.JevCommandUI.setClaim(failed);
  assert.equal(ui.el('claim-edit-action').hidden, true);
  assert.equal(ui.el('invoice-issue-action').hidden, true);
  assert.equal(ui.el('retry-action').hidden, false);
  assert.match(ui.el('retry-description').textContent, /reimbursement purpose check couldn’t finish/);
});

test('latest rollback never erases prior ambiguous persistence or claims a global rollback', async () => {
  const h = harness(); const spec = h.build('initial', { raw: claim().evidence });
  const first = h.manager.submit(spec); const bytes = h.calls[0].options.body;
  h.calls[0].reject(new Error('ambiguous original invocation')); await first;
  const second = h.manager.resubmit();
  respond(h.calls[1], bodyFor(spec, { command_result: null, error: { code: 'PROVIDER_CONFIGURATION_REQUIRED' } }), 503); await second;
  const state = h.manager.snapshot();
  assert.equal(state.slot.uncertain, true); assert.equal(state.slot.serialized, bytes);
  assert.match(state.receipt.label, /Latest invocation configuration rollback confirmed/);
  assert.match(state.receipt.label, /Earlier persistence remains unresolved/);
  assert.doesNotMatch(state.receipt.label, /no admission or response count accepted/);
  assert.equal(JSON.parse(h.storage.getItem(h.window.JevCommands.storageKey)).uncertain, true);
});

test('latest rollback preserves previously known source across ambiguity and reload', async () => {
  const h = harness(); const spec = h.build('revision', { claim: claim(), raw: claim().evidence, action: 'SEMANTIC_RESPONSE' });
  const first = h.manager.submit(spec);
  respond(h.calls[0], bodyFor(spec, { error: { code: 'PROVIDER_CONFIGURATION_REQUIRED' } }), 503); await first;
  const second = h.manager.resubmit(); h.calls[1].reject(new Error('ambiguous follow-up')); await second;
  const recovered = harness(h.storage); const third = recovered.manager.resubmit();
  respond(recovered.calls[0], bodyFor(spec, { command_result: null, error: { code: 'PROVIDER_CONFIGURATION_REQUIRED' } }), 503); await third;
  const state = recovered.manager.snapshot();
  assert.equal(state.slot.uncertain, true); assert.equal(state.slot.sourceKnown, true);
  assert.match(state.slot.label, /previously known admission\/source is preserved/);
  assert.equal(state.slot.serialized, h.calls[0].options.body);
});

test('saved allowance explanations render safely in independent command and progression receipts', async () => {
  for (const progression of [false, true]) {
    const ui = setup(true); ui.el('claim-employee_id').value = 'employee';
    ui.el('claim-form').fire('submit');
    const post = ui.calls[0], request = JSON.parse(post.options.body);
    const message = 'Requested INR 99999999999999.010 exceeds recorded INR -0.01 for BROADBAND (MONTHLY 2026-09). <b>saved</b>';
    const body = bodyFor({ kind: 'initial', body: request });
    const restriction = { outcome: 'POLICY_RESTRICTION', anchor: { status: 'POLICY_RESTRICTION' }, allowance_restriction_message: message };
    if (progression) body.progression = { stop: 'DECIDED', reason_code: 'FINAL_ALLOWANCE_EXCEEDED', stages: [], recorded_outcome: { ...restriction, reason_code: 'FINAL_ALLOWANCE_EXCEEDED' } };
    else Object.assign(body.command_result, restriction);
    ui.employee('another'); respond(post, body, 201); await flush();
    assert.equal(ui.el('receipt-summary').textContent, 'Claim closed · Policy restriction');
    assert.equal(ui.el('receipt-label').textContent, message);
    assert.ok(ui.el('command-receipt').textContent.includes(message));
    assert.equal(ui.el('command-receipt').find('b').length, 0);
    assert.match(ui.el('current-body').textContent, /Select a claim/);
    ui.calls.at(-1).reject(new Error('read failed')); await flush();
    assert.ok(ui.el('command-receipt').textContent.includes(message));
  }
});


test('navigation preserves revision mode, exact command identities and unresolved restrictions', async () => {
  const ui = setup(true); const current = claim(); ui.window.JevCommandUI.setClaim(current);
  ui.el('edit-selected').fire('click'); ui.el('revision-action').value = 'SEMANTIC_RESPONSE'; ui.el('revision-action').fire('change');
  ui.el('claim-employee_justification').value = 'dirty response';
  for (const name of ['overview', 'my-claims', 'allowances', 'decision-explorer', 'new-claim']) ui.el(`nav-${name}`).fire('click');
  assert.equal(ui.el('workspace-title').textContent, 'Revise claim');
  assert.equal(ui.el('nav-claim-form-label').textContent, 'Revise claim');
  assert.equal(ui.el('revision-action').value, 'SEMANTIC_RESPONSE');
  assert.equal(ui.el('claim-employee_justification').value, 'dirty response');
  ui.el('claim-form').fire('submit'); const request = ui.calls[0];
  assert.equal(JSON.parse(request.options.body).action, 'SEMANTIC_RESPONSE');
  request.reject(new Error('lost response')); await flush();
  for (const name of ['overview', 'my-claims', 'allowances', 'decision-explorer', 'new-claim']) {
    ui.el(`nav-${name}`).fire('click');
    assert.equal(ui.el('command-status').hidden, false);
    assert.equal(ui.el('command-recovery').hidden, false);
    assert.equal(ui.el('submit-evidence').disabled, true);
  }
  assert.equal(ui.calls.length, 1);
  ui.el('resubmit-command').fire('click'); assert.equal(ui.calls[1].options.body, request.options.body);
  assert.equal(ui.calls[1].url, request.url);
});

test('the stale revision opens the original claim without replacing draft entries', () => {
  const ui = setup(true);
  const original = claim('original');
  ui.window.JevCommandUI.setClaim(original);
  ui.el('edit-selected').fire('click');
  assert.match(ui.el('revision-subject').textContent, /Running shoes.*Invoice 001/);
  assert.equal(ui.el('open-latest-claim').hidden, true);
  ui.el('claim-employee_justification').value = 'My draft answer';
  ui.window.JevCommandUI.setClaim(claim('other'));
  assert.equal(ui.el('open-latest-claim').hidden, false);
  ui.el('open-latest-claim').fire('click');
  assert.equal(ui.el('view-claim-detail').hidden, false);
  assert.equal(ui.el('panel-summary').hidden, false);
  assert.ok(ui.calls.some(call => call.url === '/api/claims/original'));
  assert.equal(ui.el('claim-employee_justification').value, 'My draft answer');
  ui.el('nav-new-claim').fire('click');
  ui.el('new-claim').fire('click');
  assert.equal(ui.el('workspace-title').textContent, 'New claim');
});

test('friendly receipts never promote admission, replay, incomplete or uncertain results to processing', () => {
  const ui = setup(true); const summarize = ui.window.JevCommandUI.receiptSummary;
  const receipt = (body, label = 'Definitive command result received.') => ({ label, body });
  assert.equal(summarize(receipt({ command_result: { outcome: 'ADMITTED' }, current_claim: { anchor: { status: 'PROCESSABLE' } } })), 'Claim submitted');
  assert.match(summarize(receipt({ progression: { recorded_outcome: { outcome: 'PROCESSABLE' } } })), /eligible for processing/);
  for (const [label, expected] of [['Historical replay received.', /Previous submission found/], ['Committed incomplete execution.', /Submission saved/], ['Persistence uncertain.', /needs attention/]]) {
    assert.match(summarize(receipt({ progression: { recorded_outcome: { outcome: 'PROCESSABLE' } } }, label)), expected);
  }
  for (const outcome of ['POLICY_RESTRICTION', 'INVALID', 'DUPLICATE_CONFLICT', 'STALE', 'NOT_EDITABLE', 'ACTION_NOT_ALLOWED', 'LIMIT_REACHED', 'CANCELLED', 'REFERRED']) {
    assert.doesNotMatch(summarize(receipt({ command_result: { outcome } })), /eligible for processing/);
  }
  const revisionRejected = receipt({ command_result: { outcome: 'POLICY_RESTRICTION', anchor: { status: 'NEED_INFO' } } });
  assert.equal(summarize({ ...revisionRejected, kind: 'revision' }), 'Revision rejected · Policy restriction');
});

test('a clarification receipt shows the question and opens a revision using fresh claim details', async () => {
  const ui = setup(true);
  ui.el('claim-form').fire('submit');
  const post = ui.calls[0];
  const spec = { kind: 'initial', body: JSON.parse(post.options.body) };
  const current = claim();
  respond(post, bodyFor(spec, {
    current_claim: current,
    progression: {
      stop: 'EMPLOYEE_ACTION', stages: [], reason_code: 'J2_UNRELIABLE',
      recorded_outcome: { outcome: 'APPLIED', reason_code: 'J2_UNRELIABLE', anchor: current.anchor },
    },
  }), 201);
  await flush();
  assert.equal(ui.el('receipt-summary').textContent, 'More information required');
  assert.equal(ui.el('receipt-label').textContent, current.context.obligation.question_text);
  assert.equal(ui.el('receipt-answer').hidden, false);
  assert.equal(ui.el('receipt-details').hidden, true);
  assert.match(ui.el('command-receipt').textContent, /HTTP 201/);

  ui.el('receipt-answer').fire('click');
  assert.equal(ui.el('view-claim-detail').hidden, false);
  assert.equal(ui.el('panel-actions').hidden, false);
  const latest = ui.calls.find(call => call.url === '/api/claims/claim');
  assert.ok(latest);
  current.anchor.state_version += 1;
  current.context.obligation.question_text = 'Please explain how you will use the item.';
  respond(latest, current);
  await flush();
  assert.equal(ui.el('view-new-claim').hidden, false);
  assert.equal(ui.el('revision-action').value, 'SEMANTIC_RESPONSE');
  const [prompt] = ui.el('revision-action').find('option');
  assert.equal(prompt.value, '');
  assert.equal(prompt.disabled, true);
  assert.equal(prompt.hidden, true);
  assert.equal(ui.el('revision-question').textContent, current.context.obligation.question_text);
  assert.match(ui.el('revision-target').textContent, /State version 3/);
  assert.equal(ui.document.activeElement, ui.el('claim-employee_justification'));
  assert.equal(ui.calls.filter(call => call.options?.method === 'POST').length, 1);
});

test('submission cards show a plain-language result and can be dismissed after the request settles', async () => {
  const ui = setup(true);
  const invoiceDate = ui.el('claim-invoice_date');
  invoiceDate.value = invoiceDate.max;
  ui.el('claim-form').fire('submit');
  const post = ui.calls[0];
  const spec = { kind: 'initial', body: JSON.parse(post.options.body) };
  assert.equal(spec.body.raw_input.invoice_date, invoiceDate.max);
  assert.match(ui.el('receipt-summary').textContent, /Submitting/);
  assert.equal(ui.el('receipt-dismiss').hidden, true);

  const conflict = bodyFor(spec);
  conflict.command_result.outcome = 'DUPLICATE_CONFLICT';
  conflict.command_result.reason_code = 'IDENTITY_ALREADY_OWNED';
  respond(post, conflict, 409);
  await flush();
  assert.equal(ui.el('receipt-summary').textContent, 'Invoice line already claimed');
  assert.match(ui.el('receipt-label').textContent, /did not create a new claim/);
  assert.equal(ui.el('receipt-details').hidden, true);
  ui.el('claim-invoice_number').value = 'INV-123';
  ui.el('claim-reimbursement_category').value = 'WELLNESS';
  ui.el('clear-evidence').fire('click');
  assert.equal(ui.el('claim-invoice_number').value, '');
  assert.equal(ui.el('claim-invoice_date').value, '');
  assert.equal(ui.el('claim-reimbursement_category').value, '');
  assert.equal(ui.document.activeElement, ui.el('claim-employee_id'));
  assert.equal(ui.calls.length, 1);
  assert.equal(ui.el('receipt-summary').textContent, 'Invoice line already claimed');
  ui.el('receipt-toggle').fire('click');
  assert.equal(ui.el('receipt-details').hidden, false);
  assert.match(ui.el('command-receipt').textContent, /HTTP 409/);

  ui.el('receipt-dismiss').fire('click');
  assert.equal(ui.el('command-status').hidden, true);
  ui.el('nav-new-claim').fire('click');
  assert.equal(ui.el('command-status').hidden, true);
  ui.el('claim-form').fire('submit');
  assert.equal(ui.el('command-status').hidden, false);
  assert.match(ui.el('receipt-summary').textContent, /Submitting/);
  assert.equal(ui.el('receipt-toggle').hidden, true);
});

test('revision invoice dates retain the original month-end window and reject typed dates outside it', () => {
  const ui = setup(true);
  const input = ui.el('claim-invoice_date');
  const initialWindow = [input.min, input.max];
  assert.match(initialWindow[0], /^\d{4}-\d{2}-\d{2}$/);
  assert.ok(initialWindow[0] < initialWindow[1]);

  const selected = { ...claim(), original_submission_date: '2024-05-31' };
  selected.evidence.invoice_date = '2024-02-29';
  ui.window.JevCommandUI.setClaim(selected);
  ui.el('edit-selected').fire('click');
  assert.equal(input.min, '2024-02-29');
  assert.equal(input.max, '2024-05-31');
  assert.equal(input.value, '2024-02-29');
  assert.equal(ui.el('invoice-date-range').hidden, false);

  ui.el('revision-action').value = 'ORDINARY_CORRECTION';
  input.value = '2024-02-28';
  input.validity = { rangeUnderflow: true };
  let reported = false;
  input.reportValidity = () => { reported = true; };
  ui.el('claim-form').fire('submit');
  assert.equal(reported, true);
  assert.equal(ui.calls.length, 0);

  ui.window.JevCommandUI.setClaim({ ...claim('another'), original_submission_date: '2025-01-01' });
  assert.deepEqual([input.min, input.max], ['2024-02-29', '2024-05-31']);
  ui.el('new-claim').fire('click');
  assert.deepEqual([input.min, input.max], initialWindow);
});
