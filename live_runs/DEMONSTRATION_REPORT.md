# JEV Expenses consolidated live evaluation

All **15 demonstration scenarios** completed on the accepted baseline, `5f246d963c7fc23ff2ef809fda50df1b3a79692a`. The run produced **23 formal command observations, 14 persisted claims, 18 evidence revisions, 42 provider attempts and 16 raw scenario recordings**. Seven claims finished `PROCESSABLE`, five `POLICY_RESTRICTION`, one `NEED_INFO` and one `HUMAN_REVIEW`. Phases 0–7 are independently approved and closed. The videos and captions are published in [GitHub Release jev-evaluation-v1](https://github.com/rajkundalia/expense-approval-using-jev/releases/tag/jev-evaluation-v1).

## Objective and method

The evaluation exercised an employee reimbursement workflow from invoice-line submission through policy assessment, clarification or correction, and final disposition. The fixtures were purposively selected to show where semantic interpretation helps, where deterministic rules govern money and state, and what evidence the employee and reviewer can inspect after a decision.

The accepted Windows checkout ran with Python 3.12.14, Typesafe SDK 0.7.5 and `typesafe/jev-1.14-20261014` via OpenRouter. The loopback application used a dedicated SQLite schema-v2 database. The business dates were 2026-12-17 and 2026-12-18 in Asia/Kolkata. Installed Edge and Playwright captured the app viewport at 1920×1080. Employees, claims and reimbursement policies were synthetic. Merchant and product names served as fixture labels.

Scenarios ran in the approved order with conditional actions tied to the observed state. Evidence included the submitted fields, app command receipts, claim anchors, history, Decision Explorer, allowance reads, transport ledger and consistent database snapshots. Dispatches were charged at the transport boundary, then reconciled with outcomes and saved evaluation IDs. The D15 endpoint checks used the live local application and current claim witnesses. [Evaluation plan and synthetic fixtures](EVALUATION_PLAN.md) · [Sanitized action observations](evidence/observations.sanitized.jsonl) · [Recording and screenshot index](VIDEO_INDEX.md)

## Decision responsibilities

| Layer | Responsibility |
| --- | --- |
| JEV J1 | Interprets the invoice item and returns the category label, distribution and confidence. A reliable match to the selected covered category is a prerequisite for J2. |
| JEV J2 | Assesses the stated purpose against the policy. The label and its reliability inform deterministic routing to a supported outcome, restriction or clarification. |
| JEV J3 | Reports advisory probability that the supplied evidence supports the evaluated policy. It has no authority over eligibility or allowance. |
| JEV J4 | Scores how completely an accepted answer addresses the clarification question, on a 0–2 rubric. Its score and confidence are independent of the eligibility decision. |
| Python and SQLite | Validate input, invoice dates and line identity, enforce duplicate ownership and invoice-period allowance, apply J1/J2 reliability gates, manage lifecycle and revision witnesses, and record a final guarded allowance charge once for a processable claim. |

J1/J2 require confidence **≥0.70** and top-two probability margin **≥0.30**. Reliability is the result of those two gates. A reliable `UNCLEAR` result can still require clarification, as D07 demonstrates. Only `PROCESSABLE` consumed allowance in this run. It means eligible for processing. The demo executes no payments, even where Decision Explorer uses prospective payment wording.

## Scenario outcomes

Every row is a completed demonstration. The last column names the formal observation IDs and charged provider attempts. All financial amounts are INR, and balance figures are amounts remaining in the applicable policy period.

| Scenario | Planned expectation | Observed outcome and financial effect | Evidence · attempts |
| --- | --- | --- | --- |
| D01 · Personal running shoes | Matching category and supported fitness purpose, then annual allowance use. | `PROCESSABLE`. Charged 2,500.00, leaving 27,500.00 of 30,000.00. The saved claim also served as D13 and D15's witness. | D01-1 · 3 |
| D02 · Shoes bought as a gift | Category match, unrelated purpose and zero consumption. | `POLICY_RESTRICTION` (`J2_UNRELATED`). Shoes matched Wellness, but the stated use was by the recipient. Balance stayed 30,000.00. | D02-1 · 3 |
| D03 · Personal smartphone | Supported handset claim under the annual smartphone policy. | `PROCESSABLE`. Charged 32,000.00, leaving 68,000.00 of 100,000.00. | D03-1 · 3 |
| D04 · Fitness watch category correction | Reliable Wellness mismatch, explicit category change, fresh J1 and conditional J2/J3. | `NEED_INFO` → `PROCESSABLE` on the same claim. The available `CATEGORY_RESPONSE` changed only the selected category and advanced evidence v1 → v2. One category response and zero semantic responses were counted. Wellness fell 30,000.00 → 9,000.00, while Smartphone stayed 100,000.00. | D04-1–2 · 4 |
| D05 · Uncovered tablet | J1 `OTHER`, terminal restriction, no J2 or J3. | `POLICY_RESTRICTION` (`J1_OTHER`). Smartphone balance stayed 100,000.00. | D05-1 · 1 |
| D06 · Work travel clarified | Ask about vague travel, then process an answer establishing the business need. | `NEED_INFO` → `PROCESSABLE` after the answer explained the client-site kickoff. Charged 850.00 once through the final-processing event. The transport policy is uncapped. | D06-1–2 · 6 |
| D07 · Partial answer and follow-up | Accept one partial answer, capture J4 and preserve any second question. | `NEED_INFO` → `NEED_INFO`, evidence v2 with one accepted response. J2 remained `UNCLEAR`. The second question remains unanswered by design, satisfying the scenario's stopping condition. Uncapped transport usage was 0.00. | D07-1–2 · 6 |
| D08 · Clarification resolves uncertainty and establishes an ineligible purpose | If asked, clarify the trip and verify that a reliable unrelated purpose produces a restriction. | Low-reliability initial `UNRELATED` routed to `NEED_INFO`. The answer established an ordinary commute, and reliable revised `UNRELATED` produced `POLICY_RESTRICTION`. Uncapped transport usage was 0.00. | D08-1–2 · 6 |
| D09 · Mobile plan with complimentary streaming | Process the cellular service where streaming carries no separate charge. | `PROCESSABLE`. The single 699.00 charge left 51.00 of the December 2026 monthly cap of 750.00. | D09-1 · 3 |
| D10 · Inseparable smartphone and earbuds bundle | Identify mixed items, then route the employee's inability to itemize for human review. | `NEED_INFO` → `HUMAN_REVIEW` via `INSEPARABLE_BUNDLE`. Claim, revision, evidence v1 and the 45,000.00 request were retained. Balance stayed 100,000.00. Benefits Team guidance was shown. | D10-1–2 · 1 |
| D11 · Request exceeds allowance | Persist the allowance restriction before semantic dispatch. | `POLICY_RESTRICTION` (`INITIAL_ALLOWANCE_EXCEEDED`). The 35,000.00 request exceeded the recorded 2026 annual balance of 30,000.00, which remained unchanged. | D11-1 · 0 |
| D12 · Running balance and recorded restriction | Process A, restrict B against the reduced balance, process C, then reopen B. | A (20,000.00) and C (6,000.00) reached `PROCESSABLE`. B (11,000.00) recorded `INITIAL_ALLOWANCE_EXCEEDED` and consumed zero. After C, B's explanation still recorded 10,000.00 while the current same-period balance was 4,000.00. Sequence 30,000.00 → 10,000.00 → 10,000.00 → 4,000.00. | D12-1 (A), D12-2 (B), D12-3 (C) · 6 |
| D13 · Duplicate invoice line | Check the date window, submit D01's exact invoice identity with a fresh command ID, and retain only D01. | The 2026-12-17 invoice qualified on 2026-12-18 under the inclusive three-calendar-month rule. The fresh command returned HTTP 409 `DUPLICATE_CONFLICT` / `IDENTITY_ALREADY_OWNED`. D01 remained `PROCESSABLE` and the balance stayed 27,500.00. | D13-1 · 0 |
| D14 · Request exceeds invoice item | Reject a 1,500.00 request against a 1,200.00 item without admitting a claim. | The browser made one POST and displayed the server's HTTP 422 `INVALID` / `INVALID_FIELDS` receipt. The claim list stayed empty and 30,000.00 remained. | D14-1 · 0 |
| D15 · Finalized claim lifecycle guards | Inspect unavailable actions and send two well-formed commands against D01's current anchor. | The UI hid correction and disabled cancellation. Two separate local endpoint checks returned HTTP 409 `NOT_EDITABLE` / `STATE_NOT_EDITABLE`. D01 remained `PROCESSABLE` at evidence v1 and state v2 with its original revision and 27,500.00 remaining. | D15-1–2 · 0 |

D12's three distinct invoices shared the same employee and annual policy period. D13 reused D01's employee, merchant, invoice number, invoice date and line with a new command ID. D15's endpoint receipts were captured separately from the UI. The correction used the current anchor and the persisted finalization context event to supply the required identifier on the terminal claim. The lifecycle guard rejected both commands with zero field validation issues and no new revision. [B’s recorded restriction](screenshots/D12-recorded-restriction.png) · [Current allowance after C](screenshots/D12-current-allowance.png) · [D14 server receipt in the browser](screenshots/D14-server-validation.png) · [D15 UI action state](screenshots/D15-finalized-actions.png)

## Observed semantic results

Parentheses in J1 and J2 show **confidence / top-two margin**. Values passed both gates unless marked below. A dash indicates no assessment in that action. J4 shows the score out of two and its separate confidence. Full distributions, provenance, question revisions and input evidence are available by observation ID. [Sanitized observations](evidence/observations.sanitized.jsonl)

| Observation | J1 category | J2 purpose | J3 probability | J4 completeness |
| --- | --- | --- | ---: | --- |
| D01-1 | WELLNESS (1.00 / 1.00) | SUPPORTED (1.00 / 1.00) | 0.99 | — |
| D02-1 | WELLNESS (1.00 / 1.00) | UNRELATED (1.00 / 1.00) | 0.01 | — |
| D03-1 | SMARTPHONE (1.00 / 1.00) | SUPPORTED (1.00 / 1.00) | 0.97 | — |
| D04-1 | WELLNESS (1.00 / 1.00) | — | — | — |
| D04-2 | WELLNESS (1.00 / 1.00) | SUPPORTED (1.00 / 1.00) | 0.98 | — |
| D05-1 | OTHER (1.00 / 1.00) | — | — | — |
| D06-1 | BUSINESS_TRANSPORT (1.00 / 1.00) | UNCLEAR (0.55 / 0.32, confidence below gate) | 0.27 | — |
| D06-2 | BUSINESS_TRANSPORT (1.00 / 1.00, reused) | SUPPORTED (1.00 / 1.00) | 0.98 | 1.91/2, confidence 0.88 |
| D07-1 | BUSINESS_TRANSPORT (1.00 / 1.00) | UNCLEAR (1.00 / 1.00) | 0.02 | — |
| D07-2 | BUSINESS_TRANSPORT (1.00 / 1.00, reused) | UNCLEAR (1.00 / 1.00) | 0.02 | 0.99/2, confidence 0.92 |
| D08-1 | BUSINESS_TRANSPORT (1.00 / 1.00) | UNRELATED (0.45 / 0.18, both below gate) | 0.02 | — |
| D08-2 | BUSINESS_TRANSPORT (1.00 / 1.00, reused) | UNRELATED (1.00 / 1.00) | 0.01 | 1.73/2, confidence 0.61 |
| D09-1 | MOBILE_BILL (1.00 / 1.00) | SUPPORTED (0.92 / 0.88) | 0.93 | — |
| D10-1 | MIXED_ITEMS (0.98 / 0.97) | — | — | — |
| D12-1 (A) | WELLNESS (0.99 / 0.98) | SUPPORTED (1.00 / 1.00) | 0.98 | — |
| D12-3 (C) | WELLNESS (0.99 / 0.98) | SUPPORTED (1.00 / 1.00) | 0.98 | — |

The initial mismatch in D04, `OTHER` in D05 and `MIXED_ITEMS` in D10 stopped progression before J2/J3. The D10 inability report, D11, D12 B and D13–D15 had no semantic execution. J4 applied only to the three accepted semantic clarification responses.

### D08 — Clarification resolves uncertainty and establishes an ineligible purpose

The initial J2 `UNRELATED` assessment had confidence 0.45 and a probability margin of 0.18, below the 0.70 and 0.30 thresholds. The application stayed in `NEED_INFO` and requested clarification. The accepted answer established that the journey was an ordinary daily commute. The revised J2 `UNRELATED` assessment had confidence 1.00 and margin 1.00 and passed both thresholds. That reliable J2 assessment drove the final `POLICY_RESTRICTION`. J4 scored clarification completeness at 1.73/2 independently of reimbursement eligibility.

### Historical J1 reuse

D06–D08 each changed only the justification in a counted semantic response on the same claim. The persisted provenance joins the version 2 J2 target to its version 1 J1 source. It records the source and target anchors, the v1–v2 evidence interval, the selected evaluation ID, `RELIABLE_CATEGORY_MATCH`, eligibility to reuse and confirmation that the result satisfied the revised J2 prerequisite. Each reuse added zero J1 dispatches. D04 changed the selected category and ran a fresh J1.

| Revised observation | Selected v1 J1 evaluation ID |
| --- | --- |
| D06-2 | `f1e1f777-ecef-425f-a137-056613627836` |
| D07-2 | `48196b0f-cc23-462b-9cbf-95a371e466a4` |
| D08-2 | `eb1593ee-7aa7-471c-8b0f-b2708fde77dd` |

## Accounting and final state

| Executed phase | Formal actions | Persisted claims added | Provider attempts | Cumulative attempts |
| --- | ---: | ---: | ---: | ---: |
| 1 · D01–D05 | 6 | 5 | 14 | 14 |
| 2 · D06–D08 | 6 | 3 | 18 | 32 |
| 3 · D09–D10 | 3 | 2 | 4 | 36 |
| 4 · D11–D15 | 8 | 4 | 6 | 42 |
| **Total** | **23** | **14** | **42** | **42/50** |

The 23 formal actions comprise 16 initial commands (14 stored claims and two rejected admissions), four accepted evidence revisions, one recorded inability and two rejected finalized-state changes. Four accepted revisions plus the 14 original versions explain the 18 persisted evidence revisions. D15's UI inspection and D12's historical readback were reads.

The provider ledger reconciled **13 J1 + 13 J2 + 13 J3 + 3 J4 = 42 executions**. Every charged dispatch had a corresponding HTTP 200 provider response and saved evaluation. Three historical J1 reuses were recorded separately. No contingency attempts were used. The 16 scenario recordings comprise one per demonstration with an additional D04 correction take. The preflight and D06's non-admitted wrapper take fall outside that count.

| Final claim state | Claims | Allowance consumed |
| --- | ---: | ---: |
| `PROCESSABLE` | 7 | INR 83,049.00 |
| `POLICY_RESTRICTION` | 5 | INR 0.00 |
| `NEED_INFO` | 1 | INR 0.00 |
| `HUMAN_REVIEW` | 1 | INR 0.00 |
| **Total** | **14** | **INR 83,049.00** |

The total consumed sums seven finalized claim amounts across different employees, policies and allowance periods. D06's uncapped usage was corroborated by its final event. D13, D14 and D15 added no claims and therefore have no additional entries in the final-state distribution. The Phase 4 snapshot passed integrity and foreign-key checks and retained the previously accepted claim rows.

## Deviations, tooling and limits

- **D04:** The available app action was the counted `CATEGORY_RESPONSE`. A confirmation dialog interrupted capture automation before the correction was sent. The original take and the same-claim correction take were both preserved, with one accepted correction.
- **D06:** A stale recording-wrapper header led to an HTTP 405 before application admission on the preliminary click. The wrapper was corrected. The rejected take produced neither a claim nor a provider dispatch, and the formal run admitted one claim.
- **D08:** The initial result's label was already `UNRELATED`, but it fell below both reliability gates. This observed branch enabled the planned clarification and completeness demonstration.
- **D10:** A recorder post-check expected a new evidence version after an inability report. Receipt, readback and footage established the correct `HUMAN_REVIEW` state with the original evidence and zero new dispatches. The evaluation-only check was corrected without repeating the action.
- **Scope:** This small, purposively selected set demonstrates workflow behavior under one baseline, model and configuration. It cannot estimate population accuracy, calibration, replay stability, or error rates. Returned confidence describes the recorded assessment. The demo used synthetic, employee-entered invoice evidence and recorded an in-app human-review referral without opening an external case.

The [progress ledger](EVALUATION_PROGRESS.md) records the phase disposition. The [publication entry point](README.md) identifies the reviewed evidence available to readers and the [video index](VIDEO_INDEX.md) records the planned cuts.
