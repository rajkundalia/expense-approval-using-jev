const { test } = require('node:test');
const assert = require('node:assert/strict');
const { setup, memoryStorage, flush, respond, claim, bodyFor } = require('./ui_test_helpers.cjs');

test('selection and pagination move focus to stable headings without stale reads stealing it', async () => {
  const ui = setup(true, memoryStorage(), true); ui.employee('employee');
  respond(ui.calls[0], { items: [{ ...claim(), requested_reimbursement: '1000.00' }], offset: 0, next_offset: 50 }); await flush();
  ui.el('claims-body').find('button')[0].fire('click');
  assert.equal(ui.document.activeElement, ui.el('current-title'));
  const old = ui.calls.find(call => call.url === '/api/claims/claim');
  respond(ui.calls[1], { items: [{ ...claim(), requested_reimbursement: '1000.00' }], offset: 0, next_offset: 50 }); await flush();
  ui.el('claims-body').find('button').at(-1).fire('click');
  assert.equal(ui.document.activeElement, ui.el('claims-title'));
  respond(old, claim()); await flush(); assert.equal(ui.document.activeElement, ui.el('claims-title'));
  respond(ui.calls.at(-1), { items: [], offset: 50, next_offset: null }); await flush();
  ui.el('claims-body').find('button')[0].fire('click');
  assert.equal(ui.document.activeElement, ui.el('claims-title'));
});

test('disabling a focused submission control moves focus to the submission card', async () => {
  const ui = setup(true); ui.el('submit-evidence').focus(); ui.el('claim-form').fire('submit');
  assert.equal(ui.document.activeElement, ui.el('command-status'));
  const post = ui.calls[0]; const spec = { kind: 'initial', body: JSON.parse(post.options.body) };
  // A response must not take focus back after the employee moves elsewhere.
  ui.el('employee').focus(); respond(post, bodyFor(spec), 201); await flush();
  assert.equal(ui.document.activeElement, ui.el('employee'));
  ui.el('submit-evidence').focus(); ui.el('claim-form').fire('submit');
  ui.calls[1].reject(new Error('ambiguous')); await flush();
  ui.el('resubmit-command').focus(); ui.el('resubmit-command').fire('click');
  assert.equal(ui.document.activeElement, ui.el('command-status'));
  respond(ui.calls[2], bodyFor({ kind: 'initial', body: JSON.parse(ui.calls[2].options.body) }, { replayed: true }), 201); await flush();
  assert.equal(ui.document.activeElement, ui.el('command-status'));
  assert.equal(ui.el('command-status').hidden, false);
});

test('storage denial and explicit forgetting retain useful focus without sending a request', async () => {
  const storage = memoryStorage(); const ui = setup(true, storage); storage.failSet = true;
  ui.el('submit-evidence').focus(); ui.el('claim-form').fire('submit'); await flush();
  assert.equal(ui.calls.length, 0); assert.equal(ui.document.activeElement, ui.el('command-status'));
  assert.match(ui.el('retained-command').textContent, /storage write failed/);
  ui.el('forget-command').focus(); ui.el('forget-command').fire('click');
  assert.equal(ui.document.activeElement, ui.el('command-status'));
  assert.equal(ui.el('submit-evidence').disabled, false);
});


test('view changes focus stable headings, Escape closes mobile navigation, late reads do not steal focus', async () => {
  const ui = setup(true); ui.employee('employee');
  ui.el('nav-decision-explorer').fire('click');
  assert.equal(ui.document.activeElement, ui.el('workspace-title'));
  respond(ui.calls[0], { items: [], offset: 0, next_offset: null }); await flush();
  assert.equal(ui.document.activeElement, ui.el('workspace-title'));
  ui.el('menu-toggle').fire('click'); assert.equal(ui.el('menu-toggle').attributes['aria-expanded'], 'true');
  ui.el('sidebar').fire('keydown', { key: 'Escape' });
  assert.equal(ui.el('menu-toggle').attributes['aria-expanded'], 'false');
  assert.equal(ui.document.activeElement, ui.el('menu-toggle'));
  ui.window.location.hash = '#allowances'; ui.windowListeners.hashchange();
  assert.equal(ui.el('view-allowances').hidden, false);
});

test('claim detail tabs use arrow keys and return to the selected row on the same page', async () => {
  const ui = setup(true); ui.employee('employee');
  respond(ui.calls[0], { items: [], offset: 0, next_offset: 50 }); await flush();
  ui.el('claims-body').find('button').at(-1).fire('click');
  respond(ui.calls[1], { items: [claim()], offset: 50, next_offset: null }); await flush();
  ui.el('claims-body').find('button')[0].fire('click');
  assert.equal(ui.el('view-claim-detail').hidden, false);
  ui.el('tab-summary').fire('keydown', { key: 'ArrowRight' });
  assert.equal(ui.document.activeElement, ui.el('tab-history'));
  assert.equal(ui.el('panel-history').hidden, false);
  assert.equal(ui.el('panel-summary').hidden, true);
  respond(ui.calls[2], { items: [claim()], offset: 50, next_offset: null }); await flush();
  const reads = ui.calls.length;
  ui.el('back-to-claims').fire('click');
  assert.equal(ui.el('view-my-claims').hidden, false);
  assert.match(ui.el('claims-body').textContent, /Page 2/);
  assert.equal(ui.calls.length, reads);
});
