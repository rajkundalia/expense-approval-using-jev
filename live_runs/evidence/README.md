# Observation and evidence contract

The [sanitized observation ledger](observations.sanitized.jsonl) contains one JSON object per formal action, with a unique `observation_id` and `schema_version: 1`. The original ledger is preserved privately. Use JSON null for unavailable values and an explicit status or reason for every assessment. Money uses exact INR decimal strings, and timestamps use ISO 8601 with offset. One observation may link to multiple calls.

| Field | Contents |
| --- | --- |
| `scenario_id, phase, action_index, timestamp, employee_id, claim_id, command_id, revision_id, evidence_version` | Synthetic identity and persisted references where assigned. Null claim/revision for rejected initial admissions. |
| `action, inputs, clarification` | Submitted field snapshot with invoice number/date/line, merchant/item/category, invoice and request amounts, purpose, exact question when issued, response, action kind, and acceptance/counter result. |
| `assessments.j1, .j2, .j3, .j4` | Each holds status, reason, evaluation ID, evidence version, provenance, model, question version, and typed result. J1/J2 include label, complete distribution, confidence, margin, thresholds, reliability and source evaluation if reused. J3 includes proposition, reported probability and advisory status. J4 includes fractional score, separate confidence and rubric probabilities. |
| `financial` | Validation, normalized-line duplicate outcome, selected policy, invoice period, cap, requested/item amount, before/after consumed and remaining, exact recorded remaining at restriction, and final recheck result when reached. Use null cap/remaining for uncapped policies. |
| `lifecycle` | Before/after status, reason codes/messages, evidence changes, four response counters, available and rejected actions, events and source IDs. |
| `provider` | Charged delta and cumulative total, ledger IDs, stage/question, dispatch status, failure class and retry linkage. Distinguish pre-dispatch errors, admitted execution, actual/uncertain remote dispatch and completed/failed response. Count a reused result zero. |
| `expected, observed, disposition, deviation_reason` | Reference deterministic assertions and anticipated semantic branch separately. Use pass, partial, blocked or fail with concrete reasons. |
| `references` | Reviewed screenshot paths, clip IDs/timecodes, allowed sanitized JSON paths, and opaque local source IDs. |

Assessment status values `executed`, `reused`, `not_reached`, `not_applicable`, `technical_failure`. Use `not_applicable` when the question has no role in the action, `not_reached` when a prerequisite or earlier branch blocks it. If result availability is uncertain, preserve the uncertainty in the reason and keep the result null pending reconciliation. Never fill in a label or probability from a UI summary or expected branch.

The current claim, History, Decision Explorer, allowance view and accepted app persistence are authoritative records. Command receipts, read snapshots and captured original response payloads are retained privately. For some failures, the saved normalized evaluation is the most detailed available record. The public derivative uses reviewed IDs and evidence references.

Keep a local attempt ledger with one row per dispatch or conservatively charged uncertain dispatch, command/claim/evaluation references and response status. Cross-check application semantic admissions and captures, decision history and available provider accounting. An admission alone does not prove provider contact. Never dispatch for calibration during the formal run. If exact counting is unavailable, keep the conservative charge and stop before any command could exceed 50.

Use SQLite's backup API after each completed live phase and before a restore-risk action, retain timestamped local copies, and verify schema, integrity and counts. Copying only the main file of an open WAL database is insufficient.
