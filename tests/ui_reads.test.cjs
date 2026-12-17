// Node's built-in runner; a small DOM double exercises production read code.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.listeners = {}; this.attributes = {}; this.value = ''; this.ownText = ''; }
  set textContent(value) { this.ownText = String(value); this.children = []; }
  get textContent() { return this.ownText + this.children.map(child => child.textContent).join(' '); }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.ownText = ''; this.children = children; }
  setAttribute(key, value) { this.attributes[key] = value; }
  addEventListener(event, listener) { this.listeners[event] = listener; }
  fire(event) { this.listeners[event]?.({ preventDefault() {} }); }
  focus() {}
  find(tag) { return this.children.flatMap(child => [ ...(child.tag === tag ? [child] : []), ...child.find(tag) ]); }
}
function setup() {
  const elements = new Map();
  const calls = [];
  const window = { fetch(url) { return new Promise((resolve, reject) => calls.push({ url, resolve, reject })); } };
  const document = {
    getElementById(id) { if (!elements.has(id)) elements.set(id, new Element('div')); return elements.get(id); },
    createElement(tag) { return new Element(tag); },
  };
  const context = vm.createContext({ window, document, console });
  for (const file of ['api.js', 'app.js']) vm.runInContext(fs.readFileSync(path.join(__dirname, '../expense_approval/static', file), 'utf8'), context);
  return { window, calls, el: document.getElementById, employee(value) { document.getElementById('employee').value = value; document.getElementById('employee').fire('input'); document.getElementById('employee-form').fire('submit'); } };
}
const flush = () => new Promise(resolve => setImmediate(resolve));
function respond(call, body, ok = true) { call.resolve({ ok, json: async () => body }); }
const summary = (id, status = null) => ({ anchor: { claim_id: id, status }, requested_reimbursement: '1000000000000000.01', message: '<img src=x onerror=alert(1)>' });
const page = (items, offset = 0, next_offset = null) => ({ items, offset, next_offset });

test('both claims tables show payment wording and disclose other messages without extra reads', async () => {
  const ui = setup();
  ui.employee('employee');
  const message = 'Attempted revision INR 3500.010 exceeded saved INR -0.01 for BROADBAND (MONTHLY 2026-09). <b>Accepted evidence preserved.</b>';
  respond(ui.calls[0], page([
    { ...summary('claim-with-message', 'POLICY_RESTRICTION'), message },
    { ...summary('claim-without-message'), message: ' ' },
    { ...summary('eligible-claim', 'PROCESSABLE'), message: 'Eligible for processing; this demo has not made a payment.' },
  ]));
  await flush();
  for (const id of ['claims-body', 'overview-claims']) {
    const panel = ui.el(id);
    const [disclosure] = panel.find('details');
    assert.equal(panel.find('details').length, 1);
    assert.equal(disclosure.find('summary')[0].textContent, 'Claim message');
    assert.equal(disclosure.find('p')[0].textContent, message);
    assert.equal(disclosure.find('b').length, 0);
    assert.match(panel.textContent, /This will be sent for payment\./);
    assert.doesNotMatch(panel.textContent, /has not made a payment/);
  }
  assert.equal(ui.calls.length, 1);
});

test('employee filtering, loading, pagination and selection clearing use returned next_offset', async () => {
  const ui = setup();
  ui.employee('a & b');
  assert.match(ui.calls[0].url, /employee_id=a%20%26%20b&limit=50&offset=0/);
  assert.match(ui.el('claims-body').textContent, /Loading/);
  respond(ui.calls[0], page([summary('claim-a', 'CANCELLED')], 0, 73)); await flush();
  assert.match(ui.el('claims-body').textContent, /Cancelled/);
  assert.match(ui.el('claims-body').textContent, /1,00,00,00,00,00,00,000\.01/);
  ui.el('claims-body').find('button').at(-1).fire('click');
  assert.match(ui.calls[1].url, /offset=73/);
  assert.match(ui.el('current-body').textContent, /Select a claim/);
  respond(ui.calls[1], page([], 73)); await flush();
  assert.match(ui.el('claims-body').textContent, /No claims/);
  ui.el('claims-body').find('button')[0].fire('click');
  assert.match(ui.calls[2].url, /offset=0/);
});

test('older successes and errors cannot overwrite employee changes or newer refreshes', async () => {
  const ui = setup(); ui.employee('old'); ui.employee('new');
  respond(ui.calls[1], page([summary('new-claim')])); await flush();
  ui.calls[0].reject(new Error('stale error')); await flush();
  assert.match(ui.el('claims-body').textContent, /new-claim/);
  assert.doesNotMatch(ui.el('claims-body').textContent, /stale error/);
  ui.el('refresh').fire('click'); ui.el('refresh').fire('click');
  respond(ui.calls[3], page([summary('latest')])); await flush();
  respond(ui.calls[2], page([summary('obsolete')])); await flush();
  assert.match(ui.el('claims-body').textContent, /latest/);
  assert.doesNotMatch(ui.el('claims-body').textContent, /obsolete/);
  ui.el('employee').value = 'unfinished edit'; ui.el('employee').fire('input');
  assert.match(ui.el('claims-body').textContent, /latest/);
  ui.el('refresh').fire('click');
  assert.equal(ui.el('employee').value, 'unfinished edit');
  assert.match(ui.calls.at(-1).url, /employee_id=new&/);
});

test('failed reads recover and invoice date changes reject old allowance errors', async () => {
  const ui = setup(); ui.employee('employee');
  respond(ui.calls[0], { error: { message: 'Read unavailable' } }, false); await flush();
  assert.match(ui.el('claims-body').textContent, /Read failed: Read unavailable/);
  ui.el('invoice-date').value = '2026-01-01'; ui.el('invoice-date').fire('input');
  const old = ui.calls.at(-1);
  ui.el('invoice-date').value = '2026-02-01'; ui.el('invoice-date').fire('input');
  const latest = ui.calls.at(-1);
  assert.match(latest.url, /invoice_date=2026-02-01/);
  respond(latest, { employee_id: 'employee', invoice_date: '2026-02-01', currency: 'INR', items: [] }); await flush();
  old.reject(new Error('old date failed')); await flush();
  assert.match(ui.el('allowances-body').textContent, /2026-02-01/);
  assert.doesNotMatch(ui.el('allowances-body').textContent, /old date failed/);
  assert.equal(ui.el('invoice-date').value, '2026-02-01');
});

test('current rendering preserves null status, independent counters, question and text safety', () => {
  const ui = setup(); const panel = ui.el('current-body');
  ui.window.JevUI.renderCurrent(panel, {
    ...summary('claim'), anchor: { claim_id: 'claim', status: null, evidence_version: 2, state_version: 3 },
    evidence: { merchant_name: '<script>evil()</script>', requested_reimbursement: '999999999999.99' },
    counters: { semantic_responses: { used: 1, limit: 2 }, reliable_item_responses: { used: 0, limit: 1 } },
    context: { obligation: { action: 'SEMANTIC_RESPONSE', question_text: 'Exact question?', fields: { item: '<b>raw</b>' } } },
    actions: [{ action: 'SEMANTIC_RESPONSE', available: true, requires_candidate_validation: true }],
  });
  assert.match(panel.textContent, /No completed decision recorded/);
  assert.match(panel.textContent, /999999999999\.99/);
  assert.match(panel.textContent, /Exact question\?/);
  assert.match(panel.textContent, /<script>evil\(\)<\/script>/);
  assert.equal(panel.find('script').length, 0);
  assert.match(ui.el('action-evidence').textContent, /1 \/ 2/);
  assert.match(ui.el('action-evidence').textContent, /0 \/ 1/);
});

test('allowances preserve decimal strings and uncapped nulls without arithmetic', () => {
  const ui = setup(); const panel = ui.el('allowances-body');
  ui.window.JevUI.renderAllowances(panel, { employee_id: '<b>employee</b>', invoice_date: '2026-12-13', currency: 'INR', items: [
    { category: 'WELLNESS', period_kind: 'ANNUAL', year: 2026, month: null, cap: '30000.00', consumed: '0.01', remaining: '29999.99' },
    { category: 'BUSINESS_HOTEL', period_kind: null, cap: null, consumed: null, remaining: null },
  ] });
  for (const text of ['30000.00', '0.01', '29999.99', 'Uncapped', 'Not applicable', '<b>employee</b>']) assert.ok(panel.textContent.includes(text));
  assert.equal(panel.find('b').length, 0);
});

test('late selected claim response cannot restore a cleared target', async () => {
  const ui = setup(); ui.employee('employee');
  respond(ui.calls[0], page([summary('a'), summary('b')])); await flush();
  ui.el('claims-body').find('button')[0].fire('click');
  const oldClaim = ui.calls.find(call => call.url === '/api/claims/a');
  ui.employee('another');
  oldClaim.reject(new Error('old claim failed')); await flush();
  assert.match(ui.el('current-body').textContent, /Select a claim/);
  assert.doesNotMatch(ui.el('current-body').textContent, /old claim failed/);
});

test('switching claims rejects the older success and terminal details stay read-only', async () => {
  const ui = setup(); ui.employee('employee');
  respond(ui.calls[0], page([summary('a'), summary('b')])); await flush();
  ui.el('claims-body').find('button')[0].fire('click');
  const old = ui.calls.find(call => call.url === '/api/claims/a');
  respond(ui.calls[1], page([summary('a'), summary('b')])); await flush();
  ui.el('claims-body').find('button')[1].fire('click');
  const latest = ui.calls.find(call => call.url === '/api/claims/b');
  const details = (id, status) => ({ ...summary(id, status), evidence: {}, counters: {}, context: {}, actions: [{ action: 'CANCELLATION', available: false, reason_code: 'STATE_NOT_EDITABLE' }] });
  respond(latest, details('b', 'PROCESSABLE')); await flush();
  respond(old, details('a', 'CANCELLED')); await flush();
  assert.match(ui.el('claim-payment').textContent, /Eligible for processing/);
  assert.match(ui.el('current-body').textContent, /This will be sent for payment\./);
  assert.match(ui.el('action-evidence').textContent, /CANCELLATION: Unavailable/);
  assert.doesNotMatch(ui.el('current-body').textContent, /CANCELLED/);
});

test('current restriction message preserves attempted amounts independently of accepted evidence', () => {
  const ui = setup(); const message = 'Attempted revision INR 3500.010 exceeds saved INR -0.01 for BROADBAND (MONTHLY 2026-09). Accepted evidence preserved.';
  ui.window.JevUI.renderCurrent(ui.el('current-body'), {
    ...summary('claim', 'POLICY_RESTRICTION'), message,
    evidence: { requested_reimbursement: '1000.00', reimbursement_category: 'WELLNESS' }, counters: {}, context: {}, actions: [],
  });
  const text = ui.el('current-body').textContent;
  assert.ok(text.includes(message)); assert.ok(text.includes('1000.00')); assert.ok(text.includes('WELLNESS'));
  assert.match(text, /Closed · Policy restriction/);
  assert.match(ui.el('action-context').textContent, /This claim is closed, so it can’t be changed or cancelled/);
});


test('five-view navigation shares snapshots without reads or identity/date mutation', async () => {
  const ui = require('./ui_test_helpers.cjs').setup(true);
  ui.el('claim-employee_id').value = 'independent claim employee';
  ui.el('claim-invoice_date').value = '2026-10-01';
  ui.el('invoice-date').value = '2026-12-15'; ui.el('invoice-date').fire('input');
  ui.employee('loaded employee');
  const list = ui.calls.find(call => call.url.includes('/api/claims?'));
  const balance = ui.calls.find(call => call.url.includes('/api/allowances?'));
  require('./ui_test_helpers.cjs').respond(list, page([summary('a')]), 200);
  require('./ui_test_helpers.cjs').respond(balance, { items: [{ category: 'WELLNESS', period_kind: 'ANNUAL', year: 2026, month: null, cap: '30000.000', consumed: '30000.010', remaining: '-0.010' }] }, 200);
  await flush(); const count = ui.calls.length;
  for (const name of ['new-claim', 'my-claims', 'decision-explorer', 'allowances', 'overview']) {
    ui.el(`nav-${name}`).fire('click');
    assert.equal(ui.el(`view-${name}`).hidden, false);
    assert.equal(ui.el(`nav-${name}`).attributes['aria-current'], 'page');
    assert.equal(ui.el('claim-employee_id').value, 'independent claim employee');
    assert.equal(ui.el('claim-invoice_date').value, '2026-10-01');
    assert.equal(ui.el('invoice-date').value, '2026-12-15');
  }
  assert.equal(ui.calls.length, count);
  assert.match(ui.el('overview-allowances').textContent, /-0\.010/);
  assert.match(ui.el('allowances-body').textContent, /30000\.000/);
  assert.equal(ui.el('allowance-date-control').parentElement, ui.el('overview-date-host'));
});

test('missing allowance values are unavailable rather than invented uncapped balances', () => {
  const ui = setup(); ui.window.JevUI.renderAllowances(ui.el('allowances-body'), { items: [{ category: '<b>unsupported</b>', cap: '100.00', remaining: null, consumed: null }] });
  assert.match(ui.el('allowances-body').textContent, /Remaining unavailable/);
  assert.equal(ui.el('allowances-body').find('b').length, 0);
});
