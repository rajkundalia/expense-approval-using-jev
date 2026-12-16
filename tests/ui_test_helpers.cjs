const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.listeners = {}; this.attributes = {}; this.value = ''; this.ownText = ''; this.checked = false; }
  set textContent(value) { this.ownText = String(value); this.children = []; }
  get textContent() { return this.ownText + this.children.map(child => child.textContent).join(' '); }
  append(...children) {
    for (const child of children) {
      if (child.parentElement) child.parentElement.children = child.parentElement.children.filter(item => item !== child);
      child.parentElement = this; this.children.push(child);
    }
  }
  replaceChildren(...children) { this.ownText = ''; this.children = children; }
  setAttribute(key, value) { this.attributes[key] = value; }
  addEventListener(event, listener) { this.listeners[event] = listener; }
  fire(event, extra = {}) { this.listeners[event]?.({ preventDefault() {}, ...extra }); }
  focus() { this.onFocus?.(); }
  find(tag) { return this.children.flatMap(child => [ ...(child.tag === tag ? [child] : []), ...child.find(tag) ]); }
}
function memoryStorage() {
  const entries = new Map();
  return {
    failGet: false, failSet: false, failRemove: false,
    getItem(key) { if (this.failGet) throw new Error('read unavailable'); return entries.get(key) ?? null; },
    setItem(key, value) { if (this.failSet) throw new Error('write unavailable'); entries.set(key, value); },
    removeItem(key) { if (this.failRemove) throw new Error('remove unavailable'); entries.delete(key); },
  };
}
function setup(commands = false, storage = memoryStorage(), history = false) {
  const elements = new Map(); const calls = []; let sequence = 0;
  const uuid = () => `00000000-0000-4000-8000-${String(++sequence).padStart(12, '0')}`;
  const windowListeners = {};
  const window = {
    location: { hash: "" }, addEventListener(event, listener) { windowListeners[event] = listener; },
    fetch(url, options) { return new Promise((resolve, reject) => calls.push({ url, options, resolve, reject })); },
    sessionStorage: storage, crypto: { randomUUID: uuid }, confirm: () => true,
  };
  const document = {
    getElementById(id) { if (!elements.has(id)) { const element = new Element('div'); element.id = id; element.onFocus = () => { document.activeElement = element; }; elements.set(id, element); } return elements.get(id); },
    createElement(tag) { return new Element(tag); },
  };
  const context = vm.createContext({ window, document, console });
  const files = commands ? ['api.js', 'commands.js', 'command-ui.js', 'app.js'] : ['api.js', 'app.js'];
  if (history) files.splice(files.length - 1, 0, 'history.js');
  for (const file of files) vm.runInContext(fs.readFileSync(path.join(__dirname, '../expense_approval/static', file), 'utf8'), context);
  return { window, document, calls, uuid, storage, windowListeners, el: document.getElementById, employee(value) { document.getElementById('employee').value = value; document.getElementById('employee').fire('input'); document.getElementById('employee-form').fire('submit'); } };
}
const flush = () => new Promise(resolve => setImmediate(resolve));
function respond(call, body, status = 200) { call.resolve({ status, ok: status < 400, json: async () => body }); }
function claim(id = 'claim') {
  const actions = ['ORDINARY_CORRECTION', 'UNCERTAIN_ITEM_RESPONSE', 'RELIABLE_ITEM_RESPONSE', 'CATEGORY_RESPONSE', 'SEMANTIC_RESPONSE', 'COMPONENT_INABILITY', 'CANCELLATION', 'TECHNICAL_RETRY'].map(action => ({ action, available: true }));
  const anchor = { claim_id: id, revision_id: 'revision', evidence_version: 1, state_version: 2, status: 'NEED_INFO' };
  return {
    anchor, message: 'Please answer', reason_code: 'SEMANTIC_CLARIFICATION', evidence_support: 'SUPPORTED',
    evidence: { employee_id: ' employee ', merchant_name: '<b>merchant</b>', invoice_number: '001', invoice_date: '2026-12-13', invoice_line_number: 1, invoice_item_name: 'Running shoes', invoice_item_amount: '1200.00', requested_reimbursement: '1000.00', reimbursement_category: 'WELLNESS', employee_justification: 'for running' },
    counters: { semantic_responses: { used: 0, limit: 2 } },
    context: { event_id: 'context', active_inability_operation_id: 'report', obligation: { action: 'SEMANTIC_RESPONSE', question_text: 'Exact question?', fields: {} } }, actions,
    technical_retry: { target: anchor, admission_operation_id: 'source-admission', question_kind: 'J2', failed_evaluation_id: 'failed-evaluation' },
  };
}
function bodyFor(spec, changes = {}) {
  return { request_operation_id: spec.body.admission_operation_id || spec.body.operation_id, command_result: { operation_id: spec.body.admission_operation_id || spec.body.operation_id, outcome: { initial: 'ADMITTED', revision: 'ADMITTED', inability: 'REFERRED', cancellation: 'CANCELLED', retry: 'TECHNICAL_RETRY' }[spec.kind], reason_code: 'RECORDED', validation_issues: [] }, progression: spec.kind === 'retry' ? { stop: 'DECIDED', reason_code: 'DONE', stages: [] } : null, current_claim: null, persistence: 'DETERMINED', replayed: false, error: null, ...changes };
}
module.exports = { setup, memoryStorage, flush, respond, claim, bodyFor };
